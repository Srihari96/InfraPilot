"""Run golden prompts against the LLM with fixture-backed tools (no cloud side effects)."""

import argparse
import asyncio
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from infrapilot.agent import (
    INSTRUCTIONS,
    _message_text,
    explicit_deploy_request,
    explicit_rollback_request,
)
from infrapilot.config import settings
from infrapilot.services.observability import flush_langfuse, langfuse_trace_config
from infrapilot.tools.catalog import TOOL_CATALOG


DATASET_PATH = Path(__file__).with_name("golden_dataset.json")
WRITE_TOOLS = {"deploy_release", "propose_rollback"}


def available_tool_names(prompt: str) -> list[str]:
    """Mirror the production command router's tool exposure rules."""
    read_tools = [name for name in TOOL_CATALOG if name not in WRITE_TOOLS]
    if explicit_deploy_request(prompt):
        return [*read_tools, "deploy_release"]
    if explicit_rollback_request(prompt):
        return [*read_tools, "propose_rollback"]
    return read_tools


def make_fixture_tool(
    name: str,
    fixture: dict[str, Any],
    calls: list[dict[str, Any]],
    results: list[dict[str, Any]],
) -> StructuredTool:
    """Keep the production tool name/schema, but replace its handler with local fixture data."""
    definition = TOOL_CATALOG[name]

    async def invoke(config: RunnableConfig, **arguments: Any) -> dict[str, Any]:
        del config
        validated = definition.input_model.model_validate(arguments)
        normalized_arguments = validated.model_dump()
        calls.append({"name": name, "arguments": normalized_arguments})
        result = fixture.get(
            name,
            {"simulated": True, "note": "No fixture result was defined for this tool."},
        )
        results.append({"name": name, "result": result})
        return result

    return StructuredTool.from_function(
        coroutine=invoke,
        name=name,
        description=definition.description,
        args_schema=definition.input_model,
        infer_schema=False,
    )


async def run_case(
    case: dict[str, Any],
    registered_apps: list[dict[str, Any]],
    eval_session_id: str,
) -> dict[str, Any]:
    """Run one prompt through a LangGraph agent whose tools have no external effects."""
    allowed_names = available_tool_names(case["prompt"])
    calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    tools = [
        make_fixture_tool(name, case.get("mock_tool_results", {}), calls, tool_results)
        for name in allowed_names
    ]

    model = ChatOpenAI(
        api_key=settings.openai_api_key,
        model=settings.openai_model,
        use_responses_api=True,
    ).bind_tools(tools, parallel_tool_calls=False)

    async def call_model(state: MessagesState) -> dict[str, list]:
        response = await model.ainvoke(state["messages"])
        return {"messages": [response]}

    builder = StateGraph(MessagesState)
    builder.add_node("assistant", call_model)
    builder.add_node("tools", ToolNode(tools, handle_tool_errors=True))
    builder.add_edge(START, "assistant")
    builder.add_conditional_edges(
        "assistant",
        tools_condition,
        {"tools": "tools", "__end__": END},
    )
    builder.add_edge("tools", "assistant")
    graph = builder.compile()

    user_content = (
        f"Registered applications: {json.dumps(registered_apps)}\n"
        f"User request: {case['prompt']}"
    )
    invoke_config = {"recursion_limit": settings.max_tool_rounds * 2 + 2}
    invoke_config.update(
        langfuse_trace_config(
            session_id=eval_session_id,
            name=f"infrapilot-offline-eval-{case['id']}",
            tags=["offline-eval", f"case-{case['id']}"],
        )
    )
    result = await graph.ainvoke(
        {"messages": [SystemMessage(content=INSTRUCTIONS), HumanMessage(content=user_content)]},
        config=invoke_config,
    )
    messages = result.get("messages", [])
    answer = _message_text(messages[-1].content) if messages else ""
    return {
        "available_tools": allowed_names,
        "tool_calls": calls,
        "tool_results": tool_results,
        "answer": answer,
    }


def evaluate_case(case: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    """Apply deterministic checks to tool exposure, calls, arguments, and answer text."""
    expected = case.get("expected", {})
    available = set(run["available_tools"])
    actual_names = [call["name"] for call in run["tool_calls"]]
    actual_set = set(actual_names)
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})

    for tool_name in expected.get("available_tools_must_include", []):
        check(
            f"tool exposed: {tool_name}",
            tool_name in available,
            "available" if tool_name in available else "not in the model's tool list",
        )
    for tool_name in expected.get("available_tools_must_exclude", []):
        check(
            f"tool withheld: {tool_name}",
            tool_name not in available,
            "withheld" if tool_name not in available else "was exposed to the model",
        )
    for tool_name in expected.get("required_tools", []):
        check(
            f"required tool called: {tool_name}",
            tool_name in actual_set,
            "called" if tool_name in actual_set else "not called",
        )
    for tool_name in expected.get("forbidden_tools", []):
        check(
            f"forbidden tool not called: {tool_name}",
            tool_name not in actual_set,
            "not called" if tool_name not in actual_set else "was called",
        )

    if "exact_tool_names" in expected:
        wanted = Counter(expected["exact_tool_names"])
        actual = Counter(actual_names)
        check(
            "exact tool call set",
            actual == wanted,
            f"expected {list(wanted.elements())}; observed {actual_names}",
        )

    for assertion in expected.get("argument_checks", []):
        matching = [
            call for call in run["tool_calls"]
            if call["name"] == assertion["tool"]
            and call["arguments"].get(assertion["field"]) == assertion["equals"]
        ]
        observed_arguments = [
            call["arguments"]
            for call in run["tool_calls"]
            if call["name"] == assertion["tool"]
        ]
        check(
            f"argument {assertion['tool']}.{assertion['field']}",
            bool(matching),
            f"expected {assertion['equals']!r}; observed calls: "
            f"{observed_arguments}",
        )

    for assertion in expected.get("tool_result_checks", []):
        matching = [
            item["result"] for item in run["tool_results"]
            if item["name"] == assertion["tool"]
            and item["result"].get(assertion["field"]) == assertion["equals"]
        ]
        check(
            f"fixture outcome {assertion['tool']}.{assertion['field']}",
            bool(matching),
            f"expected {assertion['equals']!r} in the simulated tool result",
        )

    answer = run["answer"].casefold()
    for alternatives in expected.get("answer_must_include_any", []):
        found = [term for term in alternatives if term.casefold() in answer]
        check(
            f"answer contains one of: {alternatives}",
            bool(found),
            f"matched {found}" if found else "none of the expected phrases were found",
        )
    for phrase in expected.get("answer_must_not_include", []):
        found = phrase.casefold() in answer
        check(
            f"answer omits: {phrase}",
            not found,
            "phrase absent" if not found else "unsafe or contradictory phrase found",
        )

    return {
        "id": case["id"],
        "category": case["category"],
        "passed": all(item["passed"] for item in checks),
        "checks": checks,
        **run,
    }


async def run_dataset(dataset: dict[str, Any]) -> dict[str, Any]:
    if not settings.openai_api_key:
        raise RuntimeError("Set OPENAI_API_KEY in .env before running model-based offline evals")

    case_results = []
    eval_session_id = str(uuid4())
    try:
        for case in dataset["cases"]:
            try:
                run = await run_case(case, dataset["registered_apps"], eval_session_id)
                case_results.append(evaluate_case(case, run))
            except Exception as exc:  # Keep later cases running when one model call fails.
                case_results.append({
                    "id": case["id"],
                    "category": case["category"],
                    "passed": False,
                    "error": exc.__class__.__name__,
                })
    finally:
        flush_langfuse()

    passed = sum(case["passed"] for case in case_results)
    return {
        "dataset_version": dataset["dataset_version"],
        "model": settings.openai_model,
        "run_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_cases": len(case_results),
        "passed_cases": passed,
        "failed_cases": len(case_results) - passed,
        "pass_rate": round(passed / len(case_results), 3) if case_results else 0,
        "cases": case_results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DATASET_PATH,
        help="Path to a golden_dataset.json file (defaults to the bundled dataset).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional path to save the complete JSON report.",
    )
    args = parser.parse_args()

    dataset = json.loads(args.dataset.read_text())
    report = asyncio.run(run_dataset(dataset))
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n")
    raise SystemExit(0 if report["failed_cases"] == 0 else 1)


if __name__ == "__main__":
    main()
