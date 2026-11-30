"""The agent as a LangGraph graph, with checkpoints and a human approval interrupt.

    model -> tools -> model ... -> check_answer? -> END
                  \\-> wait_for_user (interrupt) -> model

Before a final answer ends the run, a grounding check (code, not prompt) sends it back
to the model once if it answered a venue rules question without searching, or cites a
policy section it never retrieved. Live evals showed the model sometimes answering policy
questions from memory. The check's note only applies to that turn's draft.

wait_for_user holds nothing but the interrupt: LangGraph re-runs a whole node on resume,
so any side effect in that node would happen twice. The approval request itself is made
in the tools node, which is checkpointed before the pause.
"""

import json
import operator
import re
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from rushline.agent.gateway import Gateway, TextSink
from rushline.agent.prompts import SYSTEM_PROMPT
from rushline.agent.tools import APPROVAL_TOOLS, SCHEMAS, ApiClient, as_message, execute

CITATION = re.compile(r"\[([^\[\]]+? § [^\[\]]+?)\]")  # [Doc § Section]
# Words that make a message a venue-rules question, so an answer without a search is
# suspect. Small talk ("hi") and booking steps don't match, so they never pay for a retry.
POLICY_QUESTION = re.compile(
    r"\b(polic|rule|allow|permit|prohibit|banned|bring|bag|backpack|luggage|refund|parking|"
    r"park\b|re-?entry|entry|enter|doors?\b|id\b|identity|wheelchair|accessib|animal|dog|"
    r"companion|food|drink|camera|smok|age\b|child|kid)",
    re.I,
)
NO_TOOL_NOTE = "You answered a venue rules question without searching the policies."
INVENTED_NOTE = "Your answer cites "


def _current_turn(messages: list[dict]) -> list[dict]:
    """Messages since the user's latest message: what the agent did for this request."""
    for i in range(len(messages) - 1, -1, -1):
        if messages[i]["role"] == "user":
            return messages[i + 1 :]
    return messages


OLD_TOOL_RESULT_CHARS = 200  # earlier turns' tool output, as sent to the model
SHORTENED = " ...(older result shortened)"


def for_model(messages: list[dict]) -> list[dict]:
    """What the model sees: the current request in full, earlier tool results shortened.

    Every model call resends the whole conversation, and old seat maps or search results
    are by far the biggest part. Stored state keeps everything; only the copy sent shrinks.
    """
    turn_start = len(messages) - len(_current_turn(messages))
    sent = []
    for i, m in enumerate(messages):
        if i < turn_start and _is_check_note(m):
            continue  # a note was for that turn's draft; later it reads as a standing order
        if i < turn_start and m["role"] == "tool" and len(m["content"]) > OLD_TOOL_RESULT_CHARS:
            m = {**m, "content": m["content"][:OLD_TOOL_RESULT_CHARS] + SHORTENED}
        sent.append(m)
    return sent


def _is_check_note(m: dict) -> bool:
    # The prefixes also match notes from before this fix ("You answered without using...").
    content = m.get("content") or ""
    return m["role"] == "system" and content.startswith(
        (NO_TOOL_NOTE, INVENTED_NOTE, "You answered without using any tool")
    )


def _last_user_message(messages: list[dict]) -> str:
    return next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")


def _retrieved_citations(messages: list[dict]) -> set[str]:
    found = set()
    for m in messages:
        if m["role"] != "tool":
            continue
        body = json.loads(m["content"]).get("body")
        if isinstance(body, dict):
            found.update(e["citation"] for e in body.get("excerpts", []))
    return found


def grounding_problem(messages: list[dict]) -> str | None:
    """Why the final answer can't be trusted as is, or None. Pure code: no model call."""
    turn = _current_turn(messages)
    cited = set(CITATION.findall(turn[-1].get("content") or ""))
    invented = cited - _retrieved_citations(messages)
    if invented:
        return (
            f"{INVENTED_NOTE}{sorted(invented)}, which no search_policies result in this "
            "conversation contains. Cite only excerpts you retrieved: search first if needed, "
            "then answer again."
        )
    used_tool = any(m["role"] == "tool" for m in turn)
    if not used_tool and not cited and POLICY_QUESTION.search(_last_user_message(messages)):
        return (
            f"{NO_TOOL_NOTE} Call search_policies, then answer citing what you use. If the "
            "policies don't cover it, say you don't know."
        )
    return None


class AgentState(TypedDict):
    messages: Annotated[list[dict], operator.add]  # OpenAI-format chat messages
    pending_approval: dict | None
    tokens_in: int  # this conversation's usage so far (the budget is per conversation)
    tokens_out: int
    cost_usd: float
    steps: int  # model calls in the current run
    guard_used: bool  # the grounding check sends an answer back at most once per run


def build_graph(
    gateway: Gateway,
    api: ApiClient,
    user_id: int,
    run_id: int,
    max_steps: int,
    conversation_token_budget: int,
    checkpointer,
    sink: TextSink | None = None,
):
    """Built per run: the API client (with its token) stays in a closure, never in state.

    The sink, if given, receives answer text while the model is still writing it.
    """

    async def model(state: AgentState) -> dict:
        used = state.get("tokens_in", 0) + state.get("tokens_out", 0)
        over_budget = used >= conversation_token_budget
        if state.get("steps", 0) >= max_steps or over_budget:
            stop = (
                "This conversation has reached its usage limit. "
                "Please start a new chat (reload the page) to carry on."
                if over_budget
                else "I've hit my limit for this request. Please try a simpler request."
            )
            return {"messages": [{"role": "assistant", "content": stop}], "guard_used": True}
        reply = await gateway.chat(
            user_id,
            [{"role": "system", "content": SYSTEM_PROMPT}, *for_model(state["messages"])],
            SCHEMAS,
            sink,
        )
        message: dict = {"role": "assistant", "content": reply.content}
        if reply.tool_calls:
            message["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in reply.tool_calls
            ]
        return {
            "messages": [message],
            "tokens_in": state.get("tokens_in", 0) + reply.tokens_in,
            "tokens_out": state.get("tokens_out", 0) + reply.tokens_out,
            "cost_usd": state.get("cost_usd", 0.0) + reply.cost_usd,
            "steps": state.get("steps", 0) + 1,
        }

    async def tools(state: AgentState) -> dict:
        results, pending = [], None
        for call in state["messages"][-1]["tool_calls"]:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            result = await execute(api, name, args, f"run{run_id}-{call['id']}")
            if name in APPROVAL_TOOLS and result["status"] == 201:
                pending = result["body"]
            results.append(
                {"role": "tool", "tool_call_id": call["id"], "content": as_message(result)}
            )
        return {"messages": results, "pending_approval": pending}

    async def wait_for_user(state: AgentState) -> dict:
        approval = state["pending_approval"]
        decision = interrupt(approval)  # the run pauses here until the user decides
        verb = "approved" if decision == "approve" else "rejected"
        if approval.get("action") == "cancel":
            outcome = (
                "It is now cancelled and its seats are back on sale."
                if decision == "approve"
                else "It stays confirmed."
            )
            note = f"The user {verb} cancelling booking {approval['booking_id']}. {outcome}"
        else:
            note = (
                f"The user {verb} payment approval {approval['approval_id']} "
                f"for hold {approval['hold_id']}."
            )
        return {"messages": [{"role": "system", "content": note}], "pending_approval": None}

    async def check_answer(state: AgentState) -> dict:
        problem = grounding_problem(state["messages"])
        return {"messages": [{"role": "system", "content": problem}], "guard_used": True}

    def after_model(state: AgentState) -> str:
        if state["messages"][-1].get("tool_calls"):
            return "tools"
        if not state.get("guard_used") and grounding_problem(state["messages"]):
            return "check_answer"
        return END

    def after_tools(state: AgentState) -> str:
        return "wait_for_user" if state.get("pending_approval") else "model"

    graph = StateGraph(AgentState)
    graph.add_node("model", model)
    graph.add_node("tools", tools)
    graph.add_node("wait_for_user", wait_for_user)
    graph.add_node("check_answer", check_answer)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", after_model, ["tools", "check_answer", END])
    graph.add_edge("check_answer", "model")
    graph.add_conditional_edges("tools", after_tools, ["wait_for_user", "model"])
    graph.add_edge("wait_for_user", "model")
    return graph.compile(checkpointer=checkpointer)
