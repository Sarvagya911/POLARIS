"""Semantic Kernel-style Plugin/Function registry & AutoGen-style ConversableAgent / GroupChat."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Callable


def kernel_function(name: str | None = None, description: str = "") -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator marking a method as a Semantic Kernel-compatible tool function."""

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, "_is_kernel_function", True)
        setattr(fn, "_kf_name", name or fn.__name__)
        setattr(fn, "_kf_description", description or (fn.__doc__ or "").strip())
        return fn

    return _decorator


class SemanticKernelRegistry:
    """Lightweight Semantic Kernel-compatible plugin & function registry."""

    def __init__(self) -> None:
        self._plugins: dict[str, dict[str, Callable[..., Any]]] = {}

    def add_plugin(self, plugin: Any, plugin_name: str) -> None:
        functions: dict[str, Callable[..., Any]] = {}
        for _, member in inspect.getmembers(plugin):
            if callable(member) and getattr(member, "_is_kernel_function", False):
                functions[getattr(member, "_kf_name")] = member
        self._plugins[plugin_name] = functions

    def list_tools(self) -> list[dict[str, str]]:
        catalog: list[dict[str, str]] = []
        for plugin_name, fns in self._plugins.items():
            for fn_name, fn in fns.items():
                catalog.append(
                    {
                        "plugin": plugin_name,
                        "function": fn_name,
                        "description": getattr(fn, "_kf_description", ""),
                    }
                )
        return catalog

    async def invoke(self, plugin_name: str, function_name: str, **kwargs: Any) -> Any:
        fn = self._plugins[plugin_name][function_name]
        if inspect.iscoroutinefunction(fn):
            return await fn(**kwargs)
        return fn(**kwargs)


@dataclass
class AgentMessage:
    """Structured message exchanged inside an AutoGen-style GroupChat."""

    sender: str
    recipient: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ConversableAgent:
    """AutoGen-style role-based agent with system prompt and shared memory."""

    name: str
    role: str
    system_prompt: str
    memory: list[AgentMessage] = field(default_factory=list)

    def receive(self, message: AgentMessage) -> None:
        self.memory.append(message)


class GroupChatLog:
    """Tracks multi-agent conversation turns and task delegations."""

    def __init__(self) -> None:
        self.messages: list[AgentMessage] = []

    def post(self, sender: str, recipient: str, content: str, metadata: dict[str, Any] | None = None) -> AgentMessage:
        msg = AgentMessage(sender=sender, recipient=recipient, content=content, metadata=metadata or {})
        self.messages.append(msg)
        return msg

    def to_dicts(self) -> list[dict[str, Any]]:
        return [
            {
                "sender": m.sender,
                "recipient": m.recipient,
                "content": m.content,
                "metadata": m.metadata,
            }
            for m in self.messages
        ]
