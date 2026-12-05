"""Optional, versioned V5 work graph with bounded DAG validation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Any

from src.domain.agent_runtime.errors import ContractMismatch


@dataclass(frozen=True, slots=True)
class WorkNode:
    node_id: str
    graph_id: str
    purpose: str
    kind: str
    state: str
    version: int
    activation_epoch: int
    dependencies: tuple[str, ...]
    join_policy: str
    capability_query: Mapping[str, Any]
    input_refs: tuple[str, ...]
    expected_outputs: tuple[str, ...]
    expected_observations: tuple[str, ...]
    side_effect_class: str
    budget_slice: Mapping[str, int]
    retry_policy: Mapping[str, Any]
    human_input_policy: str
    checkpoint_ref: str | None = None


@dataclass(frozen=True, slots=True)
class WorkGraph:
    graph_id: str
    task_id: str
    goal_revision: int
    version: int
    state: str
    root_node_ids: tuple[str, ...]
    nodes: tuple[WorkNode, ...]
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        node_map = {item.node_id: item for item in self.nodes}
        if len(node_map) != len(self.nodes) or len(self.nodes) > 256:
            raise ContractMismatch("work graph node identities must be unique and bounded")
        if any(root not in node_map for root in self.root_node_ids):
            raise ContractMismatch("work graph root is missing")
        for node in self.nodes:
            if node.graph_id != self.graph_id or any(dep not in node_map for dep in node.dependencies):
                raise ContractMismatch("work graph contains an undeclared dependency")
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node_id: str) -> None:
            if node_id in visiting:
                raise ContractMismatch("work graph must be acyclic")
            if node_id in visited:
                return
            visiting.add(node_id)
            for dependency in node_map[node_id].dependencies:
                visit(dependency)
            visiting.remove(node_id)
            visited.add(node_id)

        for identity in node_map:
            visit(identity)

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def edge_count(self) -> int:
        return sum(len(item.dependencies) for item in self.nodes)

    def ready_nodes(self, settled: frozenset[str]) -> tuple[WorkNode, ...]:
        return tuple(item for item in self.nodes if item.state in {"PENDING", "READY"}
                     and set(item.dependencies) <= settled)
