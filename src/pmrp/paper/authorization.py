"""Fail-closed authorization for one in-process paper session."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from pmrp.schemas.enums import ExchangeName, RiskDecisionStatus, Side
from pmrp.schemas.events import RiskApprovedEvent
from pmrp.schemas.identifiers import (
    AccountId,
    ContractId,
    ExchangeId,
    MarketId,
    OutcomeId,
    StrategyId,
)
from pmrp.simulation.errors import SimulationInputError


class PaperApprovalStore(Protocol):
    async def matches_risk_approval(self, event: RiskApprovedEvent) -> bool: ...


class PaperAccountBindingStore(Protocol):
    async def lock_paper_account(
        self, *, account_id: AccountId, exchange: ExchangeName
    ) -> bool: ...


class PaperKillSwitchStore(Protocol):
    async def lock_paper_execution_clear(
        self,
        *,
        account_id: AccountId,
        exchange_id: ExchangeId,
        market_id: MarketId,
        strategy_id: StrategyId,
    ) -> bool: ...


class PaperAuthorizationTransaction(Protocol):
    @property
    def canonical_events(self) -> PaperApprovalStore: ...

    @property
    def kill_switches(self) -> PaperKillSwitchStore: ...

    @property
    def paper_accounts(self) -> PaperAccountBindingStore: ...


@dataclass(frozen=True, slots=True)
class PaperExecutionScope:
    """The one simulated account, strategy and buy instrument admitted to a session."""

    exchange: ExchangeName
    account_id: AccountId
    strategy_id: StrategyId
    market_id: MarketId
    contract_id: ContractId
    outcome_id: OutcomeId

    def __post_init__(self) -> None:
        if not isinstance(self.exchange, ExchangeName):
            raise TypeError("paper execution scope requires a canonical exchange")
        for value, identifier in (
            (self.account_id, AccountId),
            (self.strategy_id, StrategyId),
            (self.market_id, MarketId),
            (self.contract_id, ContractId),
            (self.outcome_id, OutcomeId),
        ):
            if not isinstance(value, identifier):
                raise TypeError("paper execution scope requires canonical identifiers")

    @property
    def exchange_id(self) -> ExchangeId:
        """Derive paper exchange scope from the canonical registry exchange key."""

        return ExchangeId(f"xchg_{self.exchange.value}")


class PaperRiskGate:
    """Hold session authorization and database controls until the order transaction ends."""

    def __init__(self, scope: PaperExecutionScope) -> None:
        self._scope = scope
        self._permit = asyncio.Lock()
        self._stopping = False

    async def stop(self) -> None:
        """Block new permits immediately, then wait for any active permit to exit."""

        self._stopping = True
        async with self._permit:
            pass

    @asynccontextmanager
    async def authorize(
        self, approval: RiskApprovedEvent, transaction: PaperAuthorizationTransaction
    ) -> AsyncIterator[None]:
        """Authorize a new order using durable evidence and transaction-scoped locks."""

        order, scope = approval.approved_order, self._scope
        if (
            approval.decision.status is not RiskDecisionStatus.APPROVED
            or order.exchange != scope.exchange.value
            or order.account_id != scope.account_id
            or order.strategy_id != scope.strategy_id
            or order.market_id != scope.market_id
            or order.contract_id != scope.contract_id
            or order.outcome_id != scope.outcome_id
            or order.side is not Side.BUY
        ):
            raise SimulationInputError(
                "approval is outside the paper session scope", reason_code="paper_scope_mismatch"
            )

        self._check_running()
        async with self._permit:
            self._check_running()
            if not await transaction.paper_accounts.lock_paper_account(
                account_id=scope.account_id, exchange=scope.exchange
            ):
                raise SimulationInputError(
                    "paper execution requires an enabled simulated account",
                    reason_code="paper_account_unregistered",
                )
            if not await transaction.canonical_events.matches_risk_approval(approval):
                raise SimulationInputError(
                    "paper execution requires a persisted risk approval",
                    reason_code="paper_approval_missing",
                )
            if not await transaction.kill_switches.lock_paper_execution_clear(
                account_id=scope.account_id,
                exchange_id=scope.exchange_id,
                market_id=scope.market_id,
                strategy_id=scope.strategy_id,
            ):
                raise SimulationInputError(
                    "a durable kill switch blocks paper execution", reason_code="paper_kill_switch"
                )
            self._check_running()
            yield

    def _check_running(self) -> None:
        if self._stopping:
            raise SimulationInputError("paper session is stopping", reason_code="paper_stopped")
