# Author: Aarav Shah
# github: github.com/aaravshah1311

"""
agent2/provider_agent.py
────────────────────────
Autonomous agent loop for CUSTOM providers (OpenAI- or Anthropic-compatible).

Mirrors agent2/agent.py's run_agent() behaviour (same tools, same DB, same
Socket.IO events) but talks to a user-registered endpoint via agent2.llm.providers
instead of the Gemini SDK. Tool execution is shared (agent2.tools.dispatch_tool
for local tools, terminal.stream_command for shell, `burp` and the
`integrations.registry` bridges for MCP tools), so a custom model gets the exact
same capabilities as Gemini.

⚠️ THE DISPATCH ORDER HERE IS THE OPPOSITE OF `agent.py`'s — shell, then the MCP
bridges, then `_LOCAL_TOOLS`, where `agent.py` checks `_LOCAL_TOOLS` first. That
is harmless for exactly one reason: `McpBridge.sanitize_name` force-prefixes every
MCP tool, so no MCP name can shadow a local one. Read
`integrations/mcp_base.py`'s docstring before relaxing anything about that prefix.

⚠️ THIS IS THE ONE AGENT LOOP THAT RUNS A **BATCH** OF TOOL CALLS, SO THE CANCEL
TOKEN IS ASKED BEFORE EVERY ONE OF THEM. Both wire formats may return several
tool calls in a single response; the guard at the top of the iteration has already
been passed by the time the second one runs, so a Stop pressed during call 1 used
to let the rest of the batch execute — `run_command`, `write_file` and
`delete_file` included. That is the whole of what Stop is for on this surface, and
it failed silently, because a cancelled turn that still ran four tools looks in
the transcript exactly like a turn that was not cancelled in time.
Abandoning a batch half-answered is safe on the wire: `messages` is reseeded from
the `user`/`assistant` rows alone on every turn, so the unanswered `tool_use` is
never sent to a provider that would reject it. Compare `agent2cli.run_agent`,
which asks `cancelled()` inside its own per-call loop, and `agent.py`, which asks
once because it runs one call per iteration.
"""

from __future__ import annotations

import json
import random
import threading
import time

from agent2.config import (
    SHELL_LABEL, MAX_AGENT_ITERS, MAX_TOOL_OUTPUT, MAX_RETRIES,
    MODES, DEFAULT_MODE,
)
from agent2.database import qall, qone, exe
from agent2.llm import providers
from agent2.llm import router
from agent2.tools import dispatch_tool, ToolContext
from agent2.terminal import stream_command
from agent2.integrations.burp_mcp import burp
from agent2.integrations import registry as mcp_registry
from agent2.llm.resilience import (
    call_with_retry, classify_error, is_blank_reply, blank_reply_notice,
)
from agent2.core.session import sessions
from agent2.core.context import MSG_ORDER_DESC
from agent2.core import workspace as _workspace
from agent2.core import diffs as _diffs
from agent2.core import recovery as _recovery
from agent2.core import broker as _broker
from agent2.core import metrics as _metrics
from agent2.core.progress import TurnProgress, stage_for_tool
from agent2.agent import (
    system_prompt, save_msg, _LOCAL_TOOLS, _tool_label, _tool_result_summary,
)

SHELL_TOOL = "run_command"


def _retry_text_only(prov: dict, messages: list[dict], system: str, stop,
                     max_tokens: int | None = None) -> str:
    """Re-ask a custom provider for plain text after a blank/filler reply.

    Mirrors agent.py's `_retry_without_tools`: dropping the tool schemas removes
    the tool-preamble pressure that makes some models answer a bare "hi" with an
    empty content block. Best-effort — returns "" if it doesn't help.
    """
    if stop.is_set():
        return ""
    try:
        result = call_with_retry(
            lambda: providers.chat(prov, messages, system, use_tools=False,
                                   max_tokens=max_tokens),
            should_stop=stop.is_set,
        )
    except Exception:
        return ""
    text = (result.get("text") or "").strip()
    return "" if is_blank_reply(text) else text


def _tool_meta(name: str, args: dict) -> dict:
    """Metadata for a saved tool_call/result row so the Web UI renders it right.

    ⚠️ EXACTLY ONE OF `cmd` / `burp` / `mcp` / `local` — `agent._tool_name` reads
    these back to rebuild the `function_call` name, and a row carrying two of them
    would let the call and its result disagree, which costs the whole turn.
    """
    if name == SHELL_TOOL:
        return {"args": args, "cmd": args.get("command", "")}
    if burp.is_burp_tool(name):
        return {"args": args, "burp": name}
    bridge = mcp_registry.resolve(name)
    if bridge is not None:
        return {"args": args, "mcp": name, "server": bridge.SERVER_KEY}
    return {"args": args, "local": name}


def _tool_desc(name: str, args: dict) -> str:
    """Human-readable description for a saved tool_call row."""
    if name == SHELL_TOOL:
        return args.get("description", "Running…")
    return _tool_label(name, args)


def _exec_tool(name: str, args: dict, sid: str, term_id: str, socketio,
               ctx: ToolContext | None = None, prog=None) -> tuple[str, bool]:
    """Run any tool by name; return (result_text, ok).

    *prog* is an optional `core.progress.TurnProgress`. It is threaded through
    here — the ONE dispatch point both wire formats (OpenAI and Anthropic) share
    — rather than at the two call sites, so the stage/queue/feed reporting cannot
    end up on only one of them.
    """
    def _report(label: str, stage: str) -> None:
        if prog:
            prog.stage(stage, label[:60])
            prog.task(label[:60], "running")

    def _done(label: str, ok: bool) -> None:
        if prog:
            prog.task(label[:60], "completed" if ok else "failed")
            prog.activity(label[:80], "success" if ok else "error")

    if name == SHELL_TOOL:
        cmd = args.get("command", "")
        desc = args.get("description", "Running…")
        socketio.emit("chat_tool_call",
                      {"command": cmd, "description": desc,
                       "shell": SHELL_LABEL, "tool": "run_command"}, room=sid)
        _report(cmd, "Executing Tools")
        if prog:
            prog.activity(f"$ {cmd[:60]}")
        # Mirrors agent.py: run_command is the one tool that does not pass
        # through `dispatch_tool`, so it records BOTH halves of its own
        # checkpoint sub-step here — in flight before, resolved after. Recovery
        # reads the in-flight half (rule 21).
        if ctx is not None:
            ctx.note_tool("run_command", detail=cmd)
        # Task 4: same attribution as `agent.py` — parity IS this module's
        # contract, and a command tracked on only one loop would make the
        # registry lie about which surface was busy.
        out, rc = stream_command(
            cmd, sid, term_id, socketio,
            task_id=ctx.current_task_id() if ctx is not None else "",
            session_id=ctx.existing_task_session() if ctx is not None else "",
        )
        if ctx is not None:
            ctx.note_tool("run_command", ok=rc == 0, detail=cmd)
        # Shell output already streams into the terminal pane; don't duplicate it
        # as a chat result block. The command-result card (item 6) comes from
        # `stream_command` itself, so this loop gets it without its own emit.
        if prog:
            prog.task(cmd[:60], "completed" if rc == 0 else "failed")
            prog.activity(f"exit {rc}  ·  {cmd[:60]}",
                          "success" if rc == 0 else "error")
        return out[:MAX_TOOL_OUTPUT], rc == 0

    if burp.is_burp_tool(name):
        socketio.emit("chat_tool_call",
                      {"command": f"{name}(…)", "description": f"Burp: {name}",
                       "shell": "Burp MCP", "tool": name}, room=sid)
        _report(f"Burp: {name}", "Executing Tools")
        r = burp.call_tool(name, args)
        out = (r.get("output") or r.get("error") or "")
        ok = "error" not in r
        socketio.emit("chat_tool_result",
                      {"tool": name, "summary": str(out)[:2000], "ok": ok}, room=sid)
        _done(f"Burp: {name}", ok)
        return str(out)[:MAX_TOOL_OUTPUT], ok

    # Task 8: every other MCP server (OWASP ZAP, …). Placed AFTER Burp for the
    # same reason as in `agent.py` — `resolve()` answers for Burp too, and Burp's
    # branch is the tested one.
    mcp_bridge = mcp_registry.resolve(name)
    if mcp_bridge is not None:
        label = f"{mcp_bridge.LABEL}: {name}"
        socketio.emit("chat_tool_call",
                      {"command": f"{name}(…)", "description": label,
                       "shell": f"{mcp_bridge.LABEL} MCP", "tool": name}, room=sid)
        _report(label, "Executing Tools")
        r = mcp_bridge.call_tool(name, args)
        out = (r.get("output") or r.get("error") or "")
        ok = "error" not in r
        socketio.emit("chat_tool_result",
                      {"tool": name, "summary": str(out)[:2000], "ok": ok}, room=sid)
        _done(label, ok)
        return str(out)[:MAX_TOOL_OUTPUT], ok

    if name in _LOCAL_TOOLS:
        label = _tool_label(name, args)
        socketio.emit("chat_tool_call",
                      {"command": f"{name}(…)", "description": label,
                       "shell": "tool", "tool": name}, room=sid)
        _report(label, stage_for_tool(name))
        # Same ordering invariant as agent.py: snapshot BEFORE the write, because
        # write_file overwrites and the old content is unrecoverable after.
        changes = _diffs.capture_for(name, args)
        r = dispatch_tool(name, args, ctx)
        summary = _tool_result_summary(name, r)
        ok = "error" not in r
        socketio.emit("chat_tool_result",
                      {"tool": name, "summary": summary[:2000], "ok": ok}, room=sid)
        # Mirrors agent.py exactly (that parity IS this module's contract): the
        # browser gets the STORED checklist, not the model's arguments.
        if name == "update_todo" and r.get("persisted"):
            from agent2.core import tasks as _tasks
            socketio.emit("chat_tasks",
                          _tasks.payload(str(r.get("session_id") or "")), room=sid)
        if changes and ok:
            for ch in changes:
                socketio.emit("chat_file_diff", ch.to_payload(), room=sid)
                _diffs.store.add(ch)
            if prog:
                prog.add_changes(changes)
        _done(label, ok)
        return summary[:MAX_TOOL_OUTPUT], ok

    return f"Unknown tool: {name}", False


def run_provider_agent(chat_id, user_message, sid, term_id, pid, socketio,
                       attachments=None, mode=None) -> None:
    """Main loop for a custom provider. `pid` is the provider id (after 'custom:').

    `mode` is the optional MODES key (e.g. "thinking"), forwarded from the
    dispatch surface to size the output ceiling; None falls back to the default
    mode, so calls that predate the parameter keep working.
    """
    ws = _workspace.current()
    session = sessions.open(sid, chat_id, workspace_id=ws.id)
    stop = session.cancel
    ctx = ToolContext(session=session, sid=sid, chat_id=chat_id)

    # Web parity with the CLI's rich UX (items 7, 8, 10, 13) — identical wiring
    # to `agent.py`, which is the contract this module is written to mirror.
    prog = TurnProgress(
        lambda ev, payload, room: socketio.emit(ev, payload, room=room),
        room=sid, chat_id=chat_id)
    prog.stage("Planning")

    def _finish() -> None:
        # Clear the transient queue BEFORE closing: those rows are pinned in the
        # topbar, so a turn ending with "Running" still there would strand it.
        prog.clear_finished()
        sessions.close(sid, chat_id)

    def _stopped(tokens: int) -> None:
        # ONE spelling of "the user pressed Stop", because five places can notice
        # it: before the model call, after a provider error, and before each tool
        # of a batch — twice, once per wire format. Five hand-written copies is
        # five chances for one to omit the `done: True` the browser needs to
        # unstick its composer, and the omission is invisible on the surface that
        # got it right.
        socketio.emit("chat_response", {"text": "_Stopped by user._", "done": True,
                                        "tokens": tokens}, room=sid)
        _finish()

    save_msg(chat_id, "user", user_message,
             {"attachments": [a["name"] for a in (attachments or [])]})

    # ── Personal Intelligence Layer ───────────────────────────────────────────
    # Learn from the ORIGINAL text the user wrote, then optionally produce an
    # enhanced copy (grammar / improvement) to send to the model. History/display
    # keep the original; only the model sees `sent_message`. All best-effort.
    project_name = (ws.metadata or {}).get("name", "")
    sent_message = user_message
    try:
        from agent2.core import pil
        pil.learn_from_message(user_message, project=project_name)
        sent_message, pil_report = pil.process_outgoing_prompt(
            user_message, project=project_name)
        if pil_report.get("changed"):
            socketio.emit("pil_enhanced", {
                "chat_id": chat_id,
                "grammar_applied": pil_report.get("grammar_applied", False),
                "grammar_edits": pil_report.get("grammar_edits", []),
                "improve_applied": pil_report.get("improve_applied", False),
                "improve_added": pil_report.get("improve_added", []),
                "final": pil_report.get("final", sent_message),
            }, room=sid)
        if random.random() < 0.10:
            threading.Thread(target=pil.optimize, daemon=True).start()
    except Exception:
        sent_message = user_message

    chat = qone("SELECT title FROM chats WHERE id=?", (chat_id,))
    if chat and chat["title"] == "New Chat":
        title = user_message.strip().replace("\n", " ")[:50]
        exe("UPDATE chats SET title=? WHERE id=?", (title, chat_id))
        socketio.emit("chat_titled", {"chat_id": chat_id, "title": title}, room=sid)

    prov = providers.get_provider(pid)
    if not prov:
        msg = "**Custom provider not found.** It may have been removed."
        save_msg(chat_id, "assistant", msg)
        socketio.emit("chat_response", {"text": msg, "done": True, "tokens": 0}, room=sid)
        _finish()
        return

    fmt = prov.get("format", "openai")

    # Lazily bring up the Burp MCP bridge so its tools are offered to the
    # custom provider too (parity with the Gemini loop).
    if burp.enabled and not burp.is_connected():
        ok, bmsg = burp.connect(timeout=8.0)
        socketio.emit("toast", {"msg": bmsg, "type": "success" if ok else "warning"}, room=sid)

    # Task 8: and every other MCP server, on the same terms. Parity with
    # `agent.py` IS this module's contract — a bridge the Gemini loop offers and
    # this one does not is a capability the user loses by switching model.
    _mcp_bridges = mcp_registry.extra_bridges()
    for _b in _mcp_bridges:
        _attempt = mcp_registry.ensure_connected(_b, timeout=8.0)
        if _attempt is not None:
            _ok, _msg = _attempt
            socketio.emit("toast",
                          {"msg": _msg, "type": "success" if _ok else "warning"}, room=sid)

    # Build message history from DB. ⚠️ THESE ROWS ARE NOT A TEXT-ONLY SEED:
    # reasoning/thinking models reject a history that lost their previous reply's
    # thinking, so `providers.history_messages` restores the opaque native
    # assistant payloads we saved under `meta.provider_state`. Tool round-trips
    # within a PREVIOUS turn are still omitted (as they always were) — the
    # persisted final assistant block is what those models require. Tool
    # round-trips within THIS turn are kept in the provider-native format below.
    history = qall(
        "SELECT role, content, meta FROM messages WHERE chat_id=? "
        f"AND role IN ('user','assistant') {MSG_ORDER_DESC} LIMIT 20",
        (chat_id,))
    history.reverse()
    messages: list[dict] = providers.history_messages(history, fmt)

    # Feed the PIL-processed copy to the model (history keeps the original). The
    # last row is the current user turn we just saved.
    if sent_message != user_message and messages and messages[-1]["role"] == "user":
        messages[-1]["content"] = sent_message

    # Recovery briefing (Task 3) — its own turn ahead of what the user typed, for
    # the same reasons as `agent.py`. Consumed once; "" when nothing is owed.
    _brief = _recovery.brief_for_chat(chat_id)
    if _brief:
        messages.insert(max(0, len(messages) - 1),
                        {"role": "user", "content": _brief})

    # ⚠️ Task 20: THE SYSTEM PROMPT IS BUILT *AFTER* THE HISTORY, not before it.
    # The Context Broker's bundle is assembled once per turn and needs the size of
    # the conversation it is being weighed against (Task 22 budgets against it), so
    # the prompt cannot be built until `messages` exists. Parity with `agent.py` is
    # this module's contract — a source the Gemini loop injects and this one does
    # not is a capability the user loses by switching model — so the bundle is
    # assembled here on the same terms and passed in the same way. A source that
    # failed is logged by `assemble()` itself, in one place for all three loops.
    _bundle = _broker.assemble(
        chat_id=chat_id, message=sent_message, surface="web",
        model_key="custom:" + str(prov.get("id") or ""),
        conversation_messages=len(messages),
        conversation_tokens=router.estimate_tokens(
            "".join(str(m.get("content") or "") for m in messages)),
    )

    system = system_prompt(burp_connected=burp.is_connected(),
                           burp_tool_count=len(burp.list_tools()),
                           mcp_blocks=[b.prompt_block() for b in _mcp_bridges],
                           context=_bundle)

    # Output ceiling for the mode the user picked on this turn. `MODES` prefers
    # an unknown key to the default mode rather than failing, so a stale mode
    # never becomes a mid-turn 400.
    _mode_cfg = MODES.get(str(mode or "")) or MODES.get(DEFAULT_MODE) \
        or MODES.get("pro") or {}
    _output_max = int(_mode_cfg.get("max_tokens") or 0) or None

    total_tokens = 0
    # One reconstruction retry per turn: a `state_missing` reply means the
    # history lost the model's own thinking, and the ONLY fix is to strip the
    # stale blocks and ask once more. Never a blind retry, never a model switch.
    _state_rebuilt = False
    for _ in range(MAX_AGENT_ITERS):
        if stop.is_set():
            _stopped(total_tokens)
            return
        prog.stage("Calling Model", str(prov.get("model_id") or "")[:40])
        try:
            def _on_retry(attempt, delay, exc):
                socketio.emit(
                    "toast",
                    {"msg": f"Network hiccup — retrying ({attempt}/{MAX_RETRIES}) in {delay:.1f}s…",
                     "type": "warning"},
                    room=sid,
                )
            _started = time.time()
            # Drop anything the current feed cannot pair — a resumed turn or a
            # partial batch must never hand the provider an orphaned tool_result
            # or a dangling tool_use.
            messages = providers.repair_feed(messages, fmt)
            result = call_with_retry(
                # `refs=…`: `messages` is REBOUND by the state_missing branch
                # below, so bind the current list at construction time — a
                # late-bound read would let an in-flight retry send the history
                # the CURRENT iteration was built from.
                lambda refs=messages: providers.chat(prov, refs, system,
                                                     max_tokens=_output_max),
                on_retry=_on_retry,
                should_stop=stop.is_set,
            )
        except Exception as exc:
            # Task 19: record the outcome and feed the breaker, exactly as the
            # Gemini loop does. ⚠️ This loop deliberately does NOT switch models on
            # failure. A custom provider is a user-configured endpoint with its own
            # key, base URL and wire format; "falling back" from it could only mean
            # sending the user's prompt to a DIFFERENT vendor they did not choose for
            # this turn — a data-egress decision no error justifies making silently.
            # So the ledger and the breaker apply (they are what `/api/models` and
            # the health surface read), and the model choice does not.
            _model_key = "custom:" + str(prov.get("id") or "")
            _kind = classify_error(exc)
            router.record_attempt(
                model=_model_key, ok=False,
                latency_ms=int((time.time() - _started) * 1000),
                primary_model=_model_key, failure_kind=_kind or "unknown",
                failure_reason=str(exc), chat_id=chat_id, session_id=sid)
            router.note_failure(_model_key, _kind)
            if stop.is_set():
                _stopped(total_tokens)
                return
            # ⚠️ state_missing is the ONE deterministic failure this loop can
            # fix in place: the request lacked the previous assistant turn's
            # thinking/reasoning, and the provider told us so. Strip the stale
            # state and re-ask ONCE — repeating the identical history would fail
            # identically, and falling back to another provider would replay (or
            # drop) state that belongs to this wire format either way.
            if _kind == "state_missing" and not _state_rebuilt:
                _state_rebuilt = True
                messages = providers.strip_native_state(messages, fmt)
                continue
            # Kind-aware hint, so the class of failure tells the user what the
            # fix is instead of burying it in a generic message.
            if _kind == "transient":
                extra = ("\n\n> Temporary network/server issue — retried "
                         "automatically. Please try again.")
            elif _kind == "context":
                extra = ("\n\n> Your message is too large for this model's input "
                         "window. Shorten the request or switch to a model with "
                         "a bigger context window.")
            elif _kind == "safety":
                extra = ("\n\n> The provider's safety policy blocked the request. "
                         "The content may need to be rephrased.")
            elif _kind == "quota":
                extra = ("\n\n> The provider's rate limit or quota is exhausted. "
                         "A different custom provider, or a retry after a pause, "
                         "will work.")
            elif _kind == "schema":
                extra = ("\n\n> The provider rejected one of Agent2's tool schemas "
                         "before the message ran. This is a build-time defect, not "
                         "your request — update Agent2, or disconnect an MCP bridge "
                         "that may be supplying the malformed tool.")
            else:
                extra = ""
            # Prefer the envelope's own `message` when the body parsed as an
            # error envelope — "thinking … must be passed back" reads better than
            # the JSON around it. Identical to `str(exc)` when nothing parsed.
            _show = providers.normalize_provider_error(exc)["message"] or str(exc)
            msg = f"**Provider error ({prov.get('model_id')}):** {_show}{extra}"
            save_msg(chat_id, "assistant", msg)
            socketio.emit("chat_response", {"text": msg, "done": True, "tokens": total_tokens}, room=sid)
            _finish()
            return

        _pid_key = "custom:" + str(prov.get("id") or "")
        router.record_attempt(model=_pid_key, ok=True,
                              latency_ms=int((time.time() - _started) * 1000),
                              primary_model=_pid_key, chat_id=chat_id, session_id=sid)
        router.note_success(_pid_key)

        # A call the model emitted as TEXT (DeepSeek's "|DSML| invoke ...", the
        # Claude-Code "<invoke ...>" shape) is recovered into a real call here and
        # RUN below, instead of dead-ending as a blank/filler reply. A no-op when
        # the provider returned a structured call, which is the common case.
        result = providers.adopt_textual_tool_calls(result)

        total_tokens += result.get("tokens", 0) or 0
        _metrics.tokens(_pid_key, result.get("tokens", 0) or 0)
        socketio.emit("token_update", {"chat_id": chat_id, "tokens": total_tokens}, room=sid)
        tool_calls = result.get("tool_calls") or []

        if not tool_calls:
            final = (result.get("text") or "").strip()

            # Same blank-reply guard as the Gemini loop: retry once with no tool
            # schemas attached before falling back to an honest notice, so a
            # simple "hi" can never come back as a bare "Done.".
            #
            # A tool call emitted as TEXT (Claude-Code `<invoke name=…>` markup
            # or the mangled ｜｜ paste artifact) is the same failure class:
            # persisted verbatim it poisons history and the next turns spiral.
            _state = providers.assistant_state(result)
            _structural = providers.is_tool_call_text(final)
            if is_blank_reply(final) or _structural:
                _retried = _retry_text_only(prov, messages, system, stop,
                                            max_tokens=_output_max)
                if _structural:
                    final = (_retried if (_retried
                                          and not providers.is_tool_call_text(_retried))
                             else "The model returned its tool call as text instead of "
                                  "calling it. Please try again — nothing ran.")
                elif _retried:
                    final = _retried
                else:
                    final = blank_reply_notice()
                # The text above came from a RE-ASK whose native payload we do
                # not hold — persist no state, or the next turn replants thinking
                # that belongs to a reply it never stored.
                _state = None

            # Persist the native assistant payload (thinking/reasoning blocks)
            # so the NEXT turn can restore them via `providers.history_messages`.
            # Opaque to this loop: the adapter owns the shape.
            save_msg(chat_id, "assistant", final,
                     {providers.PROVIDER_STATE_KEY: _state} if _state else None)
            socketio.emit("chat_response", {"text": final, "done": True, "tokens": total_tokens}, room=sid)
            # Items 8 + 10, same as the Gemini loop: close the trail, then report
            # what the turn did. `file_summary` self-gates on files > 0.
            prog.stage("Done")
            prog.file_summary()
            _finish()
            return

        # Append the assistant turn (native format) then execute each tool.
        # ⚠️ The cancel token is asked before EVERY call in the batch, not once per
        # iteration — see the module docstring for why abandoning a half-answered
        # batch is safe on the wire.
        if fmt == "anthropic":
            # Rebuild from the adapter: some Anthropic-compat emulators return
            # text AFTER tool_use (or drop tool_use from raw_content), and the
            # server then rejects our next tool_result as orphaned. The adapter
            # reorders/synthesises so every tool_result's id is matched two
            # messages down, and strips null inputs that emulators reject even
            # though the schema allows the absent key.
            messages.append({"role": "assistant",
                             "content": providers.anthropic_assistant_content(result)})
            tool_results = []
            for tc in tool_calls:
                if stop.is_set():
                    _stopped(total_tokens)
                    return
                out, ok = _exec_tool(tc["name"], tc["args"], sid, term_id, socketio, ctx, prog)
                save_msg(chat_id, "tool_call", _tool_desc(tc["name"], tc["args"]),
                         _tool_meta(tc["name"], tc["args"]))
                save_msg(chat_id, "tool_result", out[:10_000],
                         {**_tool_meta(tc["name"], tc["args"]), "ok": ok})
                tool_results.append({"type": "tool_result", "tool_use_id": tc["id"],
                                     "content": out or "(no output)"})
            messages.append({"role": "user", "content": tool_results})
        else:  # openai
            raw_assistant = result.get("raw_assistant")
            if isinstance(raw_assistant, dict):
                rebuilt = {"role": "assistant",
                           "content": raw_assistant.get("content") or result.get("text", "")}
                call_rows = []
                for tc_row in (raw_assistant.get("tool_calls") or []):
                    if not isinstance(tc_row, dict):
                        continue
                    fn = tc_row.get("function")
                    if isinstance(fn, dict):
                        try:
                            args = json.loads(fn.get("arguments") or "{}")
                        except Exception:
                            args = {}
                        fn = {**fn, "arguments": json.dumps(providers.strip_null_args(args))}
                        tc_row = {**tc_row, "function": fn}
                    call_rows.append(tc_row)
                if call_rows:
                    rebuilt["tool_calls"] = call_rows
                messages.append(rebuilt)
            else:
                messages.append(
                    {"role": "assistant", "content": result.get("text", ""),
                     "tool_calls": [
                         {"id": tc["id"], "type": "function",
                          "function": {"name": tc["name"],
                                       "arguments": json.dumps(tc["args"])}}
                         for tc in tool_calls]})
            for tc in tool_calls:
                if stop.is_set():
                    _stopped(total_tokens)
                    return
                out, ok = _exec_tool(tc["name"], tc["args"], sid, term_id, socketio, ctx, prog)
                save_msg(chat_id, "tool_call", _tool_desc(tc["name"], tc["args"]),
                         _tool_meta(tc["name"], tc["args"]))
                save_msg(chat_id, "tool_result", out[:10_000],
                         {**_tool_meta(tc["name"], tc["args"]), "ok": ok})
                messages.append({"role": "tool", "tool_call_id": tc["id"],
                                 "content": out or "(no output)"})

    msg = f"Agent reached max iterations ({MAX_AGENT_ITERS})."
    save_msg(chat_id, "assistant", msg)
    socketio.emit("chat_response", {"text": msg, "done": True, "tokens": total_tokens}, room=sid)
    _finish()
