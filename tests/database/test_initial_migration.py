"""Database integration tests for the initial Alembic migration."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from pmrp.adapters import AdapterProtocolError
from pmrp.adapters.polymarket.websocket import PolymarketWebSocketSubscriptionPlan
from pmrp.clock import FrozenClock, ReplayClock
from pmrp.events import (
    DeterministicEventIdentifierGenerator,
    EventFactory,
    default_event_type_registry,
)
from pmrp.market_data.polymarket import subscribe_recorded_polymarket
from pmrp.paper.accounts import PaperAccountBootstrap, PaperAccountSeed
from pmrp.paper.authorization import PaperExecutionScope, PaperRiskGate
from pmrp.paper.execution import PaperFillPlanner
from pmrp.paper.lifecycle import PaperOrderLifecycle
from pmrp.paper.workflow import PaperExecutionWorkflow
from pmrp.portfolio import (
    ACCOUNT_POSITION_COST,
    ACCOUNT_REALIZED_TRADING_PNL,
    RECONCILIATION_SEVERITY_UNKNOWN,
    FillAccountingWorkflow,
    PortfolioEventFactory,
    PortfolioProjectionError,
    PositionBackfillWorkflow,
    ReconciliationEventWorkflow,
    SettlementAccountingWorkflow,
    SettlementCorrectionWorkflow,
    SettlementPostingResult,
    apply_fill_to_position,
    apply_fill_to_position_v2,
    build_fill_journal_entry,
    build_reconciliation_mismatch,
    build_reconciliation_result,
    derive_settlement_journal_entry_id,
)
from pmrp.risk import (
    RISK_RECONCILIATION_UNHEALTHY_STATUS_REASON,
    ReconciliationHealthRule,
    RiskContext,
    RiskReconciliationHealthState,
)
from pmrp.risk.events import MARKET_DATA_EVENT_ID_ATTRIBUTE, MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE
from pmrp.schemas.enums import (
    Environment,
    ExchangeName,
    LiquidityRole,
    OrderStatus,
    OrderType,
    RiskDecisionStatus,
    Side,
    TimeInForce,
)
from pmrp.schemas.events import RISK_APPROVED_EVENT_TYPE, RiskApprovedEvent
from pmrp.schemas.identifiers import (
    AccountId,
    ContractId,
    EventId,
    ExchangeId,
    FillId,
    MarketId,
    StrategyId,
)
from pmrp.schemas.market_data import OrderBookLevel, OrderBookSnapshot
from pmrp.schemas.numeric import Money
from pmrp.schemas.orders import ApprovedOrder, Fill, Order, OrderIntent, OrderStateTransition
from pmrp.schemas.portfolio import (
    EXACT_JOURNAL_PNL_ATTRIBUTION_VERSION,
    CashBalance,
    PnlAttribution,
    Position,
    PositionV2,
    ReconciliationMismatch,
    ReconciliationResult,
    ReconciliationStatus,
    Settlement,
    SettlementStatus,
)
from pmrp.schemas.risk import KillSwitchScope, KillSwitchState, RiskDecision, RiskRuleResult
from pmrp.schemas.serialization import canonical_sha256
from pmrp.simulation.errors import SimulationInputError
from pmrp.simulation.fee_models import FeeRule, FeeTableModel
from pmrp.storage import (
    SqlAlchemyPortfolioUnitOfWork,
    create_database_engine,
    create_session_factory,
    database_config_from_environment,
)
from pmrp.storage.errors import (
    ConcurrencyConflictError,
    DuplicateRecordError,
    InvariantViolationError,
    StorageError,
)
from pmrp.storage.models import ExchangeAccountRow, FillRow
from pmrp.storage.raw_partitions import provision_raw_exchange_month
from pmrp.storage.repositories import (
    CanonicalEventContract,
    CashBalanceRepository,
    FillIdRepository,
    FillRecord,
    FillRepository,
    JournalEntryRepository,
    KillSwitchRepository,
    OrderRepository,
    OutboxMessageRepository,
    PnlAttributionRepository,
    PositionRepository,
    ReconciliationResultRepository,
)
from pmrp.storage.repositories.raw_exchange import RawExchangeArchive

pytestmark = [pytest.mark.database, pytest.mark.integration]

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
LOGICAL_SCHEMAS = (
    "pmrp_core",
    "pmrp_raw",
    "pmrp_event",
    "pmrp_market",
    "pmrp_execution",
    "pmrp_portfolio",
    "pmrp_risk",
    "pmrp_research",
    "pmrp_ops",
    "pmrp_audit",
)


def test_migrations_upgrade_downgrade_and_reupgrade_empty_database() -> None:
    _require_database_url()
    alembic_config = _alembic_config()

    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    assert asyncio.run(_migration_state()) == (
        "0024_paper_account_seeds",
        LOGICAL_SCHEMAS,
        True,
    )
    assert asyncio.run(_schema_registry_state()) == (
        True,
        ("schema_name", "schema_version"),
        ("ix_schema_registry__category",),
        ("ck_schema_registry__schema_version",),
        (),
        (),
    )
    asyncio.run(_assert_schema_registry_version_constraint())
    assert asyncio.run(_exchange_registry_state()) == (
        True,
        ("exchange",),
        True,
        ("account_id",),
        ("fk_exchange_accounts__exchange__exchanges",),
        ("ix_exchange_accounts__exchange_environment",),
        False,
        "{}",
        False,
        "{}",
    )
    asyncio.run(_assert_exchange_account_foreign_key_constraint())
    assert asyncio.run(_raw_exchange_record_state()) == (
        True,
        ("received_at", "raw_record_id"),
        ("ck_exchange_records__payload_storage",),
        (
            "ix_exchange_records__channel_received",
            "ix_exchange_records__exchange_received",
            "ix_exchange_records__payload_hash",
        ),
        True,
        "application/json",
        "{}",
        b"\x01\x02",
    )
    asyncio.run(_assert_raw_exchange_record_payload_constraint())
    asyncio.run(_assert_public_market_archive_round_trips())
    assert asyncio.run(_canonical_event_state()) == (
        True,
        ("event_id",),
        True,
        ("occurred_at", "event_id"),
        ("ck_canonical_events__schema_version",),
        (
            "ix_canonical_events__correlation",
            "ix_canonical_events__market_time",
            "ix_canonical_events__order_time",
            "ix_canonical_events__type_time",
        ),
        True,
        "{}",
        "{}",
        "sha256:event",
    )
    asyncio.run(_assert_event_id_unique_constraint())
    asyncio.run(_assert_canonical_event_schema_version_constraint())
    assert asyncio.run(_event_processing_state()) == (
        True,
        ("consumer_name", "event_id"),
        ("ix_processed_events__time",),
        True,
        ("outbox_id",),
        ("uq_outbox_messages__event_id_topic",),
        ("ix_outbox_messages__pending",),
        "(published_at IS NULL)",
        0,
        True,
        True,
    )
    asyncio.run(_assert_outbox_event_topic_unique_constraint())
    assert asyncio.run(_idempotency_dead_letter_state()) == (
        True,
        ("subject_id", "operation", "idempotency_key"),
        ("ix_idempotency_records__expires",),
        True,
        True,
        True,
        ("dead_letter_id",),
        ("ix_dead_letter_records__unresolved",),
        "(resolved_at IS NULL)",
        True,
        True,
    )
    asyncio.run(_assert_idempotency_primary_key_constraint())
    assert asyncio.run(_market_catalog_state()) == (
        True,
        ("market_id",),
        ("uq_markets__exchange_exchange_market_id",),
        (
            "ck_markets__payout_per_unit",
            "ck_markets__quantity_increment",
            "ck_markets__tick_size",
        ),
        (
            "ix_markets__exchange_status",
            "ix_markets__status_closes",
            "ix_markets__updated",
        ),
        True,
        "{}",
        0,
        True,
        ("outcome_id",),
        ("fk_outcomes__market_id__markets",),
        (
            "uq_outcomes__market_id_normalized_name",
            "uq_outcomes__market_id_outcome_index",
        ),
        ("ix_outcomes__market",),
        True,
        "{}",
        True,
        ("contract_id",),
        (
            "fk_contracts__market_id__markets",
            "fk_contracts__outcome_id__outcomes",
        ),
        ("uq_contracts__market_id_outcome_id",),
        ("ix_contracts__market_active",),
        "0.010000000000000000",
    )
    asyncio.run(_assert_market_catalog_constraints())
    assert asyncio.run(_order_books_trades_state()) == (
        True,
        ("market_id", "contract_id"),
        (
            "fk_order_book_snapshots__contract_id__contracts",
            "fk_order_book_snapshots__market_id__markets",
        ),
        ("ix_order_book_snapshots__exchange_updated",),
        0,
        True,
        True,
        ("exchange_occurred_at", "trade_id"),
        ("ck_trades__quantity",),
        True,
        (
            "ix_trades__contract_time",
            "ix_trades__market_time",
        ),
        True,
        "0.420000000000000000",
        "12.500000000000000000",
    )
    asyncio.run(_assert_order_books_trades_constraints())
    assert asyncio.run(_strategy_model_metadata_state()) == (
        True,
        ("strategy_type", "strategy_version"),
        True,
        True,
        ("strategy_id",),
        ("fk_strategy_instances__type_version__strategy_definitions",),
        ("ix_strategy_instances__state_health",),
        0,
        "1000.000000000000000000",
        True,
        ("strategy_id", "configuration_version"),
        ("fk_strategy_configurations__strategy_id__strategy_instances",),
        ("uq_strategy_configurations__strategy_id_configuration_hash",),
        False,
        True,
        ("model_id", "model_version"),
        ("ix_model_artifacts__approval",),
        True,
        True,
    )
    asyncio.run(_assert_strategy_model_metadata_constraints())
    assert asyncio.run(_signals_features_state()) == (
        True,
        ("generated_at", "signal_id"),
        ("ck_signals__fair_probability",),
        True,
        (
            "ix_signals__market_time",
            "ix_signals__strategy_time",
        ),
        True,
        "0.050000000000000000",
        "0.620000000000000000",
        "0.900000000000000000",
        True,
        ("observed_at", "feature_snapshot_id"),
        True,
        ("ix_feature_snapshots__market_time",),
        True,
        True,
    )
    asyncio.run(_assert_signals_features_constraints())
    assert asyncio.run(_order_storage_state()) == (
        True,
        ("intent_id",),
        (
            "ck_order_intents__limit_price",
            "ck_order_intents__quantity",
        ),
        ("uq_order_intents__strategy_id_idempotency_key",),
        ("ix_order_intents__strategy_time",),
        True,
        ("sig_01j00000000000000000000001",),
        "10.000000000000000000",
        True,
        ("order_id",),
        (
            "ck_orders__fill_balance",
            "ck_orders__filled_quantity",
            "ck_orders__quantity",
            "ck_orders__remaining_quantity",
        ),
        (
            "uq_orders__exchange_account_client_order_id",
            "uq_orders__exchange_account_exchange_order_id",
        ),
        (
            "ix_orders__account_status",
            "ix_orders__active",
            "ix_orders__strategy_created",
        ),
        True,
        True,
        0,
        "10.000000000000000000",
        "0.000000000000000000",
        "10.000000000000000000",
        True,
        ("transition_id",),
        ("fk_order_transitions__order_id__orders",),
        ("uq_order_transitions__order_version",),
        ("ix_order_transitions__order_time",),
        True,
        True,
    )
    asyncio.run(_assert_order_storage_constraints())
    asyncio.run(_assert_atomic_order_claim_and_history())
    assert asyncio.run(_fills_registry_state()) == (
        True,
        ("exchange_occurred_at", "fill_id"),
        ("ck_fills__quantity",),
        True,
        (
            "ix_fills__account_time",
            "ix_fills__order_time",
        ),
        True,
        "0.420000000000000000",
        "2.500000000000000000",
        "0.010000000000000000",
        "0.005000000000000000",
        True,
        ("exchange", "account_id", "exchange_fill_id"),
        ("uq_fill_ids__fill_id",),
        True,
    )
    asyncio.run(_assert_fills_registry_constraints())
    asyncio.run(_assert_fill_id_repository_claims())
    asyncio.run(_assert_fill_repository_appends_once())
    assert asyncio.run(_portfolio_storage_state()) == (
        True,
        ("position_id",),
        ("uq_positions__exchange_account_contract",),
        ("ix_positions__account_market",),
        0,
        "5.000000000000000000",
        "0.420000000000000000",
        "0.000000000000000000",
        "0.000000000000000000",
        "0.000000000000000000",
        "0.000000000000000000",
        True,
        ("balance_id",),
        ("uq_cash_balances__exchange_account_currency",),
        ("ck_cash_balances__balance_identity",),
        0,
        "990.000000000000000000",
        "10.000000000000000000",
        "1000.000000000000000000",
        True,
        ("journal_entry_id",),
        ("uq_journal_entries__source_event_id",),
        ("ix_journal_entries__reference",),
        True,
        True,
        ("journal_entry_id", "line_number"),
        ("fk_journal_lines__journal_entry_id__journal_entries",),
        ("ix_journal_lines__account_currency",),
        "2.100000000000000000",
        "-2.100000000000000000",
    )
    asyncio.run(_assert_portfolio_storage_constraints())
    asyncio.run(_assert_v2_fill_journal_clears_cost())
    asyncio.run(_assert_v2_wide_fill_journal_round_trips())
    asyncio.run(_assert_atomic_fill_accounting_workflow())
    asyncio.run(_assert_atomic_paper_execution_workflow())
    try:
        asyncio.run(_assert_paper_account_opening_funds())
        with pytest.raises(
            DBAPIError, match="cannot downgrade while paper opening-funds claims exist"
        ):
            command.downgrade(alembic_config, "0023_position_carrying_cost")
    finally:
        asyncio.run(_clear_paper_seed_migration_fixture())
    asyncio.run(_assert_audited_position_backfill())
    asyncio.run(_assert_atomic_settlement_accounting_workflow())
    assert asyncio.run(_pnl_settlements_state()) == (
        True,
        ("attribution_id",),
        ("ix_pnl_attributions__strategy_period",),
        "1.250000000000000000",
        "0.100000000000000000",
        "0.010000000000000000",
        "0.005000000000000000",
        "0.020000000000000000",
        "0.500000000000000000",
        "1.825000000000000000",
        True,
        True,
        ("settlement_id",),
        ("fk_settlements__correction_of_settlement_id__settlements",),
        ("ix_settlements__market_created",),
        True,
        ("out_01j00000000000000000000001",),
        True,
        "1.000000000000000000",
    )
    asyncio.run(_assert_pnl_settlements_constraints())
    asyncio.run(_assert_exact_pnl_attribution_round_trip())
    assert asyncio.run(_risk_storage_state()) == (
        True,
        ("risk_limit_id",),
        ("ix_risk_limits__active_scope",),
        True,
        True,
        0,
        "100.000000000000000000",
        True,
        ("evaluated_at", "risk_decision_id"),
        True,
        (
            "ix_risk_decisions__intent",
            "ix_risk_decisions__status_time",
        ),
        True,
        "10.000000000000000000",
        "0.420000000000000000",
        True,
        True,
        ("breach_id",),
        ("ix_risk_breaches__open_severity",),
        True,
        True,
        "125.000000000000000000",
        "100.000000000000000000",
    )
    asyncio.run(_assert_risk_storage_constraints())
    assert asyncio.run(_risk_input_snapshot_state()) == (
        True,
        ("risk_input_snapshot_id",),
        (
            "ck_risk_input_snapshots__available_balance",
            "ck_risk_input_snapshots__gross_exposure",
            "ck_risk_input_snapshots__market_data_age",
            "ck_risk_input_snapshots__open_order_quantity",
        ),
        (
            "ix_risk_input_snapshots__account_market_time",
            "ix_risk_input_snapshots__payload_hash",
            "ix_risk_input_snapshots__strategy_time",
        ),
        True,
        True,
        "12.500000000000000000",
        "2.000000000000000000",
        "1000.000000000000000000",
        "50.000000000000000000",
        "-5.000000000000000000",
        "1.250000000000000000",
        "-0.500000000000000000",
        1500,
        True,
        True,
        "sha256:risk-input-snapshot",
    )
    asyncio.run(_assert_risk_input_snapshot_constraints())
    asyncio.run(_assert_paper_kill_switch_activation_is_ordered())
    assert asyncio.run(_kill_switch_reservations_state()) == (
        True,
        ("kill_switch_id",),
        ("uq_kill_switches__active_scope",),
        True,
        True,
        True,
        0,
        True,
        True,
        ("reservation_id",),
        ("uq_capital_reservations__intent_id",),
        ("ix_capital_reservations__active_expiry",),
        True,
        "10.000000000000000000",
        "4.200000000000000000",
    )
    asyncio.run(_assert_kill_switch_reservations_constraints())
    assert asyncio.run(_reconciliation_state()) == (
        True,
        ("reconciliation_id",),
        ("ix_reconciliation_runs__account_time",),
        True,
        True,
        0,
        0,
        0,
        0,
        False,
        True,
        ("mismatch_id",),
        ("fk_reconciliation_mismatches__reconciliation_runs",),
        ("ix_reconciliation_mismatches__run",),
        True,
        "position",
        "high",
    )
    asyncio.run(_assert_reconciliation_constraints())
    asyncio.run(_assert_reconciliation_repository_inserts_parent_before_mismatches())
    asyncio.run(_assert_durable_reconciliation_holds_risk_gate())
    assert asyncio.run(_replay_simulation_state()) == (
        True,
        ("replay_session_id",),
        ("ix_replay_sessions__state_created",),
        True,
        "10.000000000000000000",
        True,
        True,
        0,
        0,
        True,
        True,
        ("replay_session_id",),
        ("fk_replay_results__replay_sessions",),
        True,
        True,
        True,
        12,
        "sha256:replay-result",
        True,
        ("simulation_session_id",),
        ("fk_simulation_sessions__replay_sessions",),
        ("ix_simulation_sessions__state_created",),
        True,
        True,
        True,
        "sha256:simulation-result",
    )
    asyncio.run(_assert_replay_simulation_constraints())
    assert asyncio.run(_market_relationships_state()) == (
        True,
        ("relationship_id",),
        ("uq_market_relationships__source_target_type",),
        ("ck_market_relationships__confidence",),
        ("ix_market_relationships__source_target",),
        "0.870000000000000000",
        True,
        True,
        "approved",
        0,
        True,
        True,
    )
    asyncio.run(_assert_market_relationship_constraints())
    assert asyncio.run(_health_audit_state()) == (
        True,
        ("captured_at", "exchange", "environment"),
        True,
        ("ix_adapter_health__exchange_time",),
        True,
        "healthy",
        True,
        True,
        True,
        True,
        True,
        0,
        True,
        True,
        ("requested_at", "audit_id"),
        True,
        ("ix_operator_audit__actor_time", "ix_operator_audit__scope_time"),
        True,
        "operator",
        "accepted",
        True,
        True,
    )
    asyncio.run(_assert_health_audit_constraints())

    command.downgrade(alembic_config, "0022_risk_input_snapshots")
    command.upgrade(alembic_config, "head")
    asyncio.run(_assert_position_carrying_cost_migration())

    command.downgrade(alembic_config, "base")
    assert asyncio.run(_schemas()) == ()

    command.upgrade(alembic_config, "head")
    assert asyncio.run(_migration_state()) == (
        "0024_paper_account_seeds",
        LOGICAL_SCHEMAS,
        True,
    )


def _require_database_url() -> None:
    if not os.environ.get("PMRP_DATABASE_URL"):
        pytest.skip("PMRP_DATABASE_URL is required for database migration tests")


def _alembic_config() -> Config:
    config = Config(str(REPOSITORY_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPOSITORY_ROOT / "migrations"))
    return config


async def _migration_state() -> tuple[str, tuple[str, ...], bool]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            revision = str(
                (
                    await connection.execute(text("SELECT version_num FROM alembic_version"))
                ).scalar_one()
            )
            extension_exists = bool(
                (
                    await connection.execute(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pgcrypto')"
                        )
                    )
                ).scalar_one()
            )
            return revision, await _schemas_for_connection(connection), extension_exists
    finally:
        await engine.dispose()


async def _schemas() -> tuple[str, ...]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            return await _schemas_for_connection(connection)
    finally:
        await engine.dispose()


async def _schema_registry_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[int, ...],
    tuple[str, ...],
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            table_exists = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM information_schema.tables
                                WHERE table_schema = 'pmrp_core'
                                  AND table_name = 'schema_registry'
                            )
                            """
                        )
                    )
                ).scalar_one()
            )
            primary_key_columns = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT a.attname
                        FROM pg_index i
                        JOIN pg_attribute a
                          ON a.attrelid = i.indrelid
                         AND a.attnum = ANY(i.indkey)
                        WHERE i.indrelid = 'pmrp_core.schema_registry'::regclass
                          AND i.indisprimary
                        ORDER BY array_position(i.indkey, a.attnum)
                        """
                    )
                )
            )
            index_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT indexname
                        FROM pg_indexes
                        WHERE schemaname = 'pmrp_core'
                          AND tablename = 'schema_registry'
                          AND indexname = 'ix_schema_registry__category'
                        ORDER BY indexname
                        """
                    )
                )
            )
            check_constraint_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT conname
                        FROM pg_constraint
                        WHERE conrelid = 'pmrp_core.schema_registry'::regclass
                          AND contype = 'c'
                        ORDER BY conname
                        """
                    )
                )
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_core.schema_registry (
                        schema_name,
                        schema_version,
                        schema_category,
                        python_model_path,
                        introduced_in_platform_version
                    )
                    VALUES (
                        'money',
                        1,
                        'value_object',
                        'pmrp.schemas.numeric.Money',
                        '0.1.0'
                    )
                    """
                )
            )
            inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT backward_compatible_with, upcaster_paths
                        FROM pmrp_core.schema_registry
                        WHERE schema_name = 'money'
                          AND schema_version = 1
                        """
                    )
                )
            ).one()
            return (
                table_exists,
                primary_key_columns,
                index_names,
                check_constraint_names,
                tuple(inserted[0]),
                tuple(inserted[1]),
            )
    finally:
        await engine.dispose()


async def _assert_schema_registry_version_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_core.schema_registry (
                                schema_name,
                                schema_version,
                                schema_category,
                                python_model_path,
                                introduced_in_platform_version
                            )
                            VALUES (
                                'invalid',
                                0,
                                'domain',
                                'pmrp.schemas.markets.Market',
                                '0.1.0'
                            )
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _exchange_registry_state() -> tuple[
    bool,
    tuple[str, ...],
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    bool,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            exchange_table_exists = await _table_exists(connection, "exchanges")
            exchange_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_core.exchanges",
            )
            account_table_exists = await _table_exists(connection, "exchange_accounts")
            account_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_core.exchange_accounts",
            )
            account_foreign_key_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT conname
                        FROM pg_constraint
                        WHERE conrelid = 'pmrp_core.exchange_accounts'::regclass
                          AND contype = 'f'
                        ORDER BY conname
                        """
                    )
                )
            )
            account_index_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT indexname
                        FROM pg_indexes
                        WHERE schemaname = 'pmrp_core'
                          AND tablename = 'exchange_accounts'
                          AND indexname = 'ix_exchange_accounts__exchange_environment'
                        ORDER BY indexname
                        """
                    )
                )
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_core.exchanges (exchange, display_name)
                    VALUES ('kalshi', 'Kalshi')
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_core.exchange_accounts (
                        account_id,
                        exchange,
                        environment
                    )
                    VALUES ('acct_shadow', 'kalshi', 'shadow')
                    """
                )
            )
            exchange_defaults = (
                await connection.execute(
                    text(
                        """
                        SELECT enabled, capabilities::text
                        FROM pmrp_core.exchanges
                        WHERE exchange = 'kalshi'
                        """
                    )
                )
            ).one()
            account_defaults = (
                await connection.execute(
                    text(
                        """
                        SELECT enabled, metadata::text
                        FROM pmrp_core.exchange_accounts
                        WHERE account_id = 'acct_shadow'
                        """
                    )
                )
            ).one()
            return (
                exchange_table_exists,
                exchange_primary_key_columns,
                account_table_exists,
                account_primary_key_columns,
                account_foreign_key_names,
                account_index_names,
                bool(exchange_defaults[0]),
                str(exchange_defaults[1]),
                bool(account_defaults[0]),
                str(account_defaults[1]),
            )
    finally:
        await engine.dispose()


async def _assert_exchange_account_foreign_key_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_core.exchange_accounts (
                                account_id,
                                exchange,
                                environment
                            )
                            VALUES ('acct_invalid', 'missing', 'shadow')
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _raw_exchange_record_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    str,
    bytes,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            await _create_raw_exchange_record_test_partition(connection)
            table_exists = await _table_exists(
                connection,
                schema_name="pmrp_raw",
                table_name="exchange_records",
            )
            primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_raw.exchange_records",
            )
            check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_raw.exchange_records",
            )
            index_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT indexname
                        FROM pg_indexes
                        WHERE schemaname = 'pmrp_raw'
                          AND tablename = 'exchange_records'
                          AND indexname IN (
                              'ix_exchange_records__exchange_received',
                              'ix_exchange_records__channel_received',
                              'ix_exchange_records__payload_hash'
                          )
                        ORDER BY indexname
                        """
                    )
                )
            )
            partitioned = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM pg_partitioned_table
                                WHERE partrelid = 'pmrp_raw.exchange_records'::regclass
                                  AND partstrat = 'r'
                            )
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_raw.exchange_records (
                        received_at,
                        raw_record_id,
                        exchange,
                        environment,
                        payload_text,
                        payload_hash
                    )
                    VALUES (
                        '2026-07-29T12:00:00Z',
                        'raw_text',
                        'kalshi',
                        'shadow',
                        '{"ok": true}',
                        'sha256:text'
                    )
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_raw.exchange_records (
                        received_at,
                        raw_record_id,
                        exchange,
                        environment,
                        payload_bytes,
                        payload_hash
                    )
                    VALUES (
                        '2026-07-29T12:00:01Z',
                        'raw_bytes',
                        'kalshi',
                        'shadow',
                        E'\\001\\002'::bytea,
                        'sha256:bytes'
                    )
                    """
                )
            )
            text_record = (
                await connection.execute(
                    text(
                        """
                        SELECT content_type, transport_metadata::text
                        FROM pmrp_raw.exchange_records
                        WHERE raw_record_id = 'raw_text'
                        """
                    )
                )
            ).one()
            binary_payload = (
                await connection.execute(
                    text(
                        """
                        SELECT payload_bytes
                        FROM pmrp_raw.exchange_records
                        WHERE raw_record_id = 'raw_bytes'
                        """
                    )
                )
            ).scalar_one()
            return (
                table_exists,
                primary_key_columns,
                check_constraint_names,
                index_names,
                partitioned,
                str(text_record[0]),
                str(text_record[1]),
                bytes(binary_payload),
            )
    finally:
        await engine.dispose()


async def _assert_public_market_archive_round_trips() -> None:
    engine = create_database_engine(database_config_from_environment(os.environ, fallback_url=None))
    clock = FrozenClock(datetime(2026, 9, 1, tzinfo=UTC))
    try:
        async with engine.begin() as connection:
            await provision_raw_exchange_month(connection, month=date(2026, 9, 1))
            await provision_raw_exchange_month(connection, month=date(2026, 9, 1))
        transport = AsyncMock()
        transport.receive_text.return_value = "  {"
        recorded_feed = await subscribe_recorded_polymarket(
            transport=transport,
            plan=PolymarketWebSocketSubscriptionPlan(token_ids=("101",)),
            clock=clock,
            connection_id="archive_roundtrip",
            environment=Environment.TEST,
            archive=RawExchangeArchive(create_session_factory(engine)),
        )
        with pytest.raises(AdapterProtocolError, match="valid JSON"):
            await recorded_feed.receive_next_frame()
        async with engine.connect() as connection:
            payload = await connection.scalar(
                text(
                    "SELECT payload_bytes FROM pmrp_raw.exchange_records WHERE connection_id = :id"
                ),
                {"id": "archive_roundtrip"},
            )
            assert payload == b"  {"
    finally:
        await engine.dispose()


async def _assert_raw_exchange_record_payload_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            await _create_raw_exchange_record_test_partition(connection)
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_raw.exchange_records (
                                received_at,
                                raw_record_id,
                                exchange,
                                environment,
                                payload_text,
                                payload_bytes,
                                payload_hash
                            )
                            VALUES (
                                '2026-07-29T12:00:02Z',
                                'raw_invalid',
                                'kalshi',
                                'shadow',
                                '{}',
                                E'\\003'::bytea,
                                'sha256:invalid'
                            )
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _canonical_event_state() -> tuple[
    bool,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    str,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            await _create_canonical_event_test_partition(connection)
            event_id_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_event",
                table_name="event_ids",
            )
            event_id_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_event.event_ids",
            )
            canonical_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_event",
                table_name="canonical_events",
            )
            canonical_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_event.canonical_events",
            )
            canonical_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_event.canonical_events",
            )
            canonical_index_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT indexname
                        FROM pg_indexes
                        WHERE schemaname = 'pmrp_event'
                          AND tablename = 'canonical_events'
                          AND indexname IN (
                              'ix_canonical_events__type_time',
                              'ix_canonical_events__market_time',
                              'ix_canonical_events__order_time',
                              'ix_canonical_events__correlation'
                          )
                        ORDER BY indexname
                        """
                    )
                )
            )
            partitioned = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM pg_partitioned_table
                                WHERE partrelid = 'pmrp_event.canonical_events'::regclass
                                  AND partstrat = 'r'
                            )
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_event.event_ids (event_id, occurred_at)
                    VALUES ('evt_01j00000000000000000000001', '2026-07-29T12:00:00Z')
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_event.canonical_events (
                        occurred_at,
                        event_id,
                        event_type,
                        schema_version,
                        received_at,
                        published_at,
                        producer,
                        correlation_id,
                        payload,
                        payload_hash
                    )
                    VALUES (
                        '2026-07-29T12:00:00Z',
                        'evt_01j00000000000000000000001',
                        'market.discovered',
                        1,
                        '2026-07-29T12:00:00.100000Z',
                        '2026-07-29T12:00:00.200000Z',
                        'test-producer',
                        'corr_01j00000000000000000000001',
                        '{"event": "ok"}'::jsonb,
                        'sha256:event'
                    )
                    """
                )
            )
            inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT quality_flags::text, attributes::text, payload_hash
                        FROM pmrp_event.canonical_events
                        WHERE event_id = 'evt_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                event_id_table_exists,
                event_id_primary_key_columns,
                canonical_table_exists,
                canonical_primary_key_columns,
                canonical_check_constraint_names,
                canonical_index_names,
                partitioned,
                str(inserted[0]),
                str(inserted[1]),
                str(inserted[2]),
            )
    finally:
        await engine.dispose()


async def _assert_event_id_unique_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_event.event_ids (event_id, occurred_at)
                            VALUES (
                                'evt_01j00000000000000000000001',
                                '2026-07-29T12:00:01Z'
                            )
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _assert_canonical_event_schema_version_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            await _create_canonical_event_test_partition(connection)
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_event.canonical_events (
                                occurred_at,
                                event_id,
                                event_type,
                                schema_version,
                                received_at,
                                published_at,
                                producer,
                                correlation_id,
                                payload,
                                payload_hash
                            )
                            VALUES (
                                '2026-07-29T12:00:02Z',
                                'evt_01j00000000000000000000002',
                                'market.discovered',
                                0,
                                '2026-07-29T12:00:02.100000Z',
                                '2026-07-29T12:00:02.200000Z',
                                'test-producer',
                                'corr_01j00000000000000000000002',
                                '{}'::jsonb,
                                'sha256:invalid-event'
                            )
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _event_processing_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    str,
    int,
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            processed_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_event",
                table_name="processed_events",
            )
            processed_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_event.processed_events",
            )
            processed_index_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT indexname
                        FROM pg_indexes
                        WHERE schemaname = 'pmrp_event'
                          AND tablename = 'processed_events'
                          AND indexname = 'ix_processed_events__time'
                        ORDER BY indexname
                        """
                    )
                )
            )
            outbox_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_event",
                table_name="outbox_messages",
            )
            outbox_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_event.outbox_messages",
            )
            outbox_unique_constraint_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT conname
                        FROM pg_constraint
                        WHERE conrelid = 'pmrp_event.outbox_messages'::regclass
                          AND contype = 'u'
                        ORDER BY conname
                        """
                    )
                )
            )
            outbox_pending_index = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            idx.relname,
                            pg_get_expr(i.indpred, i.indrelid)
                        FROM pg_index i
                        JOIN pg_class idx ON idx.oid = i.indexrelid
                        WHERE i.indrelid = 'pmrp_event.outbox_messages'::regclass
                          AND idx.relname = 'ix_outbox_messages__pending'
                        """
                    )
                )
            ).one()

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_event.processed_events (
                        consumer_name,
                        event_id,
                        processing_version,
                        result_hash
                    )
                    VALUES (
                        'research-indexer',
                        'evt_01j00000000000000000000003',
                        'v1',
                        'sha256:result'
                    )
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_event.outbox_messages (
                        event_id,
                        topic,
                        partition_key,
                        payload
                    )
                    VALUES (
                        'evt_01j00000000000000000000003',
                        'canonical-events',
                        'mkt_01j00000000000000000000001',
                        '{"ok": true}'::jsonb
                    )
                    """
                )
            )
            inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            publish_attempts,
                            created_at IS NOT NULL,
                            available_at IS NOT NULL
                        FROM pmrp_event.outbox_messages
                        WHERE event_id = 'evt_01j00000000000000000000003'
                          AND topic = 'canonical-events'
                        """
                    )
                )
            ).one()
            return (
                processed_table_exists,
                processed_primary_key_columns,
                processed_index_names,
                outbox_table_exists,
                outbox_primary_key_columns,
                outbox_unique_constraint_names,
                (str(outbox_pending_index[0]),),
                str(outbox_pending_index[1]),
                int(inserted[0]),
                bool(inserted[1]),
                bool(inserted[2]),
            )
    finally:
        await engine.dispose()


async def _assert_outbox_event_topic_unique_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_event.outbox_messages (
                                event_id,
                                topic,
                                payload
                            )
                            VALUES (
                                'evt_01j00000000000000000000003',
                                'canonical-events',
                                '{}'::jsonb
                            )
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _idempotency_dead_letter_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    str,
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            idempotency_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_core",
                table_name="idempotency_records",
            )
            idempotency_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_core.idempotency_records",
            )
            idempotency_index_names = tuple(
                str(row[0])
                for row in await connection.execute(
                    text(
                        """
                        SELECT indexname
                        FROM pg_indexes
                        WHERE schemaname = 'pmrp_core'
                          AND tablename = 'idempotency_records'
                          AND indexname = 'ix_idempotency_records__expires'
                        ORDER BY indexname
                        """
                    )
                )
            )
            dead_letter_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_ops",
                table_name="dead_letter_records",
            )
            dead_letter_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_ops.dead_letter_records",
            )
            dead_letter_unresolved_index = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            idx.relname,
                            pg_get_expr(i.indpred, i.indrelid)
                        FROM pg_index i
                        JOIN pg_class idx ON idx.oid = i.indexrelid
                        WHERE i.indrelid = 'pmrp_ops.dead_letter_records'::regclass
                          AND idx.relname = 'ix_dead_letter_records__unresolved'
                        """
                    )
                )
            ).one()

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_core.idempotency_records (
                        subject_id,
                        operation,
                        idempotency_key,
                        request_hash,
                        status,
                        response_status,
                        response_headers,
                        response_body,
                        expires_at
                    )
                    VALUES (
                        'operator_01j00000000000000000000001',
                        'submit-order-intent',
                        'idem_01j00000000000000000000001',
                        'sha256:request',
                        'completed',
                        201,
                        '{"content-type": "application/json"}'::jsonb,
                        '{"ok": true}'::jsonb,
                        '2026-07-30T12:00:00Z'
                    )
                    """
                )
            )
            idempotency_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            created_at IS NOT NULL,
                            response_headers::text,
                            response_body::text
                        FROM pmrp_core.idempotency_records
                        WHERE subject_id = 'operator_01j00000000000000000000001'
                          AND operation = 'submit-order-intent'
                          AND idempotency_key = 'idem_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_ops.dead_letter_records (
                        dead_letter_id,
                        source_event_id,
                        consumer_name,
                        failure_category,
                        exception_type,
                        exception_message,
                        first_failed_at,
                        last_failed_at,
                        retry_count,
                        payload_reference,
                        replayable
                    )
                    VALUES (
                        'dlq_01j00000000000000000000001',
                        'evt_01j00000000000000000000003',
                        'research-indexer',
                        'validation',
                        'ValueError',
                        'invalid payload',
                        '2026-07-29T12:01:00Z',
                        '2026-07-29T12:02:00Z',
                        2,
                        'pmrp_event.canonical_events/evt_01j00000000000000000000003',
                        true
                    )
                    """
                )
            )
            dead_letter_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            created_at IS NOT NULL,
                            replayable
                        FROM pmrp_ops.dead_letter_records
                        WHERE dead_letter_id = 'dlq_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                idempotency_table_exists,
                idempotency_primary_key_columns,
                idempotency_index_names,
                bool(idempotency_inserted[0]),
                str(idempotency_inserted[1]) == '{"content-type": "application/json"}',
                str(idempotency_inserted[2]) == '{"ok": true}',
                dead_letter_primary_key_columns,
                (str(dead_letter_unresolved_index[0]),),
                str(dead_letter_unresolved_index[1]),
                dead_letter_table_exists,
                bool(dead_letter_inserted[0]) and bool(dead_letter_inserted[1]),
            )
    finally:
        await engine.dispose()


async def _assert_idempotency_primary_key_constraint() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(
                        text(
                            """
                            INSERT INTO pmrp_core.idempotency_records (
                                subject_id,
                                operation,
                                idempotency_key,
                                request_hash,
                                status,
                                expires_at
                            )
                            VALUES (
                                'operator_01j00000000000000000000001',
                                'submit-order-intent',
                                'idem_01j00000000000000000000001',
                                'sha256:duplicate',
                                'completed',
                                '2026-07-30T12:00:00Z'
                            )
                            """
                        )
                    )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def _market_catalog_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    int,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            market_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_market",
                table_name="markets",
            )
            market_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_market.markets",
            )
            market_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_market.markets",
                constraint_type="u",
            )
            market_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_market.markets",
            )
            market_index_names = await _index_names(
                connection,
                schema_name="pmrp_market",
                table_name="markets",
                expected_names=(
                    "ix_markets__exchange_status",
                    "ix_markets__status_closes",
                    "ix_markets__updated",
                ),
            )
            market_updated_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%updated_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_market'
                              AND tablename = 'markets'
                              AND indexname = 'ix_markets__updated'
                            """
                        )
                    )
                ).scalar_one()
            )
            outcome_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_market",
                table_name="outcomes",
            )
            outcome_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_market.outcomes",
            )
            outcome_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_market.outcomes",
                constraint_type="f",
            )
            outcome_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_market.outcomes",
                constraint_type="u",
            )
            outcome_index_names = await _index_names(
                connection,
                schema_name="pmrp_market",
                table_name="outcomes",
                expected_names=("ix_outcomes__market",),
            )
            contract_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_market",
                table_name="contracts",
            )
            contract_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_market.contracts",
            )
            contract_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_market.contracts",
                constraint_type="f",
            )
            contract_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_market.contracts",
                constraint_type="u",
            )
            contract_index_names = await _index_names(
                connection,
                schema_name="pmrp_market",
                table_name="contracts",
                expected_names=("ix_contracts__market_active",),
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_market.markets (
                        market_id,
                        exchange,
                        exchange_market_id,
                        title,
                        outcome_type,
                        status,
                        closes_at,
                        currency,
                        payout_per_unit,
                        tick_size,
                        quantity_increment,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        'mkt_01j00000000000000000000001',
                        'kalshi',
                        'FED-26SEP-T4.50',
                        'Federal funds target rate above 4.50%',
                        'binary',
                        'open',
                        '2026-09-30T20:00:00Z',
                        'USD',
                        1.000000000000000000,
                        0.010000000000000000,
                        1.000000000000000000,
                        '2026-07-29T12:00:00Z',
                        '2026-07-29T12:00:00Z'
                    )
                    """
                )
            )
            market_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT tags::text, aggregate_version
                        FROM pmrp_market.markets
                        WHERE market_id = 'mkt_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_market.outcomes (
                        outcome_id,
                        market_id,
                        name,
                        normalized_name,
                        outcome_index,
                        payout_per_unit
                    )
                    VALUES (
                        'out_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'Yes',
                        'yes',
                        0,
                        1.000000000000000000
                    )
                    """
                )
            )
            outcome_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT is_tradeable, metadata::text
                        FROM pmrp_market.outcomes
                        WHERE outcome_id = 'out_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_market.contracts (
                        contract_id,
                        market_id,
                        outcome_id,
                        display_name,
                        tick_size,
                        quantity_increment,
                        min_order_quantity,
                        active,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        'ctr_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        'Yes',
                        0.010000000000000000,
                        1.000000000000000000,
                        1.000000000000000000,
                        true,
                        '2026-07-29T12:00:00Z',
                        '2026-07-29T12:00:00Z'
                    )
                    """
                )
            )
            contract_tick_size = (
                await connection.execute(
                    text(
                        """
                        SELECT tick_size
                        FROM pmrp_market.contracts
                        WHERE contract_id = 'ctr_01j00000000000000000000001'
                        """
                    )
                )
            ).scalar_one()
            return (
                market_table_exists,
                market_primary_key_columns,
                market_unique_constraint_names,
                market_check_constraint_names,
                market_index_names,
                market_updated_index_descending,
                str(market_inserted[0]),
                int(market_inserted[1]),
                outcome_table_exists,
                outcome_primary_key_columns,
                outcome_foreign_key_names,
                outcome_unique_constraint_names,
                outcome_index_names,
                bool(outcome_inserted[0]),
                str(outcome_inserted[1]),
                contract_table_exists,
                contract_primary_key_columns,
                contract_foreign_key_names,
                contract_unique_constraint_names,
                contract_index_names,
                str(contract_tick_size),
            )
    finally:
        await engine.dispose()


async def _assert_market_catalog_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_market.markets (
            market_id,
            exchange,
            exchange_market_id,
            title,
            outcome_type,
            status,
            currency,
            payout_per_unit,
            tick_size,
            quantity_increment,
            created_at,
            updated_at
        )
        VALUES (
            'mkt_01j00000000000000000000002',
            'kalshi',
            'NEGATIVE-PAYOUT',
            'Invalid market',
            'binary',
            'open',
            'USD',
            -1.000000000000000000,
            0.010000000000000000,
            1.000000000000000000,
            '2026-07-29T12:00:00Z',
            '2026-07-29T12:00:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_market.outcomes (
            outcome_id,
            market_id,
            name,
            normalized_name,
            outcome_index,
            payout_per_unit
        )
        VALUES (
            'out_01j00000000000000000000002',
            'mkt_missing',
            'No',
            'no',
            1,
            1.000000000000000000
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_market.contracts (
            contract_id,
            market_id,
            outcome_id,
            display_name,
            tick_size,
            quantity_increment,
            active,
            created_at,
            updated_at
        )
        VALUES (
            'ctr_01j00000000000000000000002',
            'mkt_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            'Duplicate Yes',
            0.010000000000000000,
            1.000000000000000000,
            true,
            '2026-07-29T12:00:00Z',
            '2026-07-29T12:00:00Z'
        )
        """
    )


async def _order_books_trades_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    int,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            await _create_trade_test_partition(connection)
            order_book_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_market",
                table_name="order_book_snapshots",
            )
            order_book_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_market.order_book_snapshots",
            )
            order_book_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_market.order_book_snapshots",
                constraint_type="f",
            )
            order_book_index_names = await _index_names(
                connection,
                schema_name="pmrp_market",
                table_name="order_book_snapshots",
                expected_names=("ix_order_book_snapshots__exchange_updated",),
            )
            trade_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_market.trades",
            )
            trade_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_market.trades",
            )
            trade_partitioned = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM pg_partitioned_table
                                WHERE partrelid = 'pmrp_market.trades'::regclass
                                  AND partstrat = 'r'
                            )
                            """
                        )
                    )
                ).scalar_one()
            )
            trade_index_names = await _index_names(
                connection,
                schema_name="pmrp_market",
                table_name="trades",
                expected_names=("ix_trades__contract_time", "ix_trades__market_time"),
            )
            trade_indexes_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT bool_and(indexdef LIKE '%exchange_occurred_at DESC%')
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_market'
                              AND tablename = 'trades'
                              AND indexname IN (
                                  'ix_trades__contract_time',
                                  'ix_trades__market_time'
                              )
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_market.order_book_snapshots (
                        market_id,
                        contract_id,
                        exchange,
                        exchange_occurred_at,
                        received_at,
                        bids,
                        asks,
                        is_valid,
                        snapshot_reason
                    )
                    VALUES (
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'kalshi',
                        '2026-07-29T12:03:00Z',
                        '2026-07-29T12:03:00.100000Z',
                        '{"levels": [{"price": "0.41", "quantity": "10"}]}'::jsonb,
                        '{"levels": [{"price": "0.42", "quantity": "12.5"}]}'::jsonb,
                        true,
                        'exchange_snapshot'
                    )
                    """
                )
            )
            order_book_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            aggregate_version,
                            updated_at IS NOT NULL,
                            bids ? 'levels'
                        FROM pmrp_market.order_book_snapshots
                        WHERE market_id = 'mkt_01j00000000000000000000001'
                          AND contract_id = 'ctr_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_market.trades (
                        exchange_occurred_at,
                        trade_id,
                        exchange,
                        exchange_trade_id,
                        market_id,
                        contract_id,
                        outcome_id,
                        price,
                        quantity,
                        liquidity_role,
                        received_at,
                        sequence,
                        source_event_id
                    )
                    VALUES (
                        '2026-07-29T12:04:00Z',
                        'trd_01j00000000000000000000001',
                        'kalshi',
                        'kalshi-trade-1',
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        0.420000000000000000,
                        12.500000000000000000,
                        'taker',
                        '2026-07-29T12:04:00.100000Z',
                        1001,
                        'evt_01j00000000000000000000003'
                    )
                    """
                )
            )
            inserted_trade = (
                await connection.execute(
                    text(
                        """
                        SELECT price, quantity
                        FROM pmrp_market.trades
                        WHERE trade_id = 'trd_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                order_book_table_exists,
                order_book_primary_key_columns,
                order_book_foreign_key_names,
                order_book_index_names,
                int(order_book_inserted[0]),
                bool(order_book_inserted[1]),
                bool(order_book_inserted[2]),
                trade_primary_key_columns,
                trade_check_constraint_names,
                trade_partitioned,
                trade_index_names,
                trade_indexes_descending,
                str(inserted_trade[0]),
                str(inserted_trade[1]),
            )
    finally:
        await engine.dispose()


async def _assert_order_books_trades_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_market.order_book_snapshots (
            market_id,
            contract_id,
            exchange,
            received_at,
            bids,
            asks,
            is_valid,
            snapshot_reason
        )
        VALUES (
            'mkt_missing',
            'ctr_01j00000000000000000000001',
            'kalshi',
            '2026-07-29T12:05:00Z',
            '{}'::jsonb,
            '{}'::jsonb,
            false,
            'missing_market'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_market.trades (
            exchange_occurred_at,
            trade_id,
            exchange,
            exchange_trade_id,
            market_id,
            contract_id,
            outcome_id,
            price,
            quantity,
            liquidity_role,
            received_at,
            source_event_id
        )
        VALUES (
            '2026-07-29T12:05:00Z',
            'trd_01j00000000000000000000002',
            'kalshi',
            'kalshi-trade-invalid',
            'mkt_01j00000000000000000000001',
            'ctr_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            0.420000000000000000,
            0.000000000000000000,
            'taker',
            '2026-07-29T12:05:00.100000Z',
            'evt_01j00000000000000000000003'
        )
        """
    )


async def _strategy_model_metadata_state() -> tuple[
    bool,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    int,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            definition_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="strategy_definitions",
            )
            definition_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.strategy_definitions",
            )
            instance_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="strategy_instances",
            )
            instance_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.strategy_instances",
            )
            instance_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_research.strategy_instances",
                constraint_type="f",
            )
            instance_index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="strategy_instances",
                expected_names=("ix_strategy_instances__state_health",),
            )
            configuration_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="strategy_configurations",
            )
            configuration_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.strategy_configurations",
            )
            configuration_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_research.strategy_configurations",
                constraint_type="f",
            )
            configuration_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_research.strategy_configurations",
                constraint_type="u",
            )
            model_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="model_artifacts",
            )
            model_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.model_artifacts",
            )
            model_index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="model_artifacts",
                expected_names=("ix_model_artifacts__approval",),
            )
            model_approval_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%trained_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_research'
                              AND tablename = 'model_artifacts'
                              AND indexname = 'ix_model_artifacts__approval'
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.strategy_definitions (
                        strategy_type,
                        strategy_version,
                        implementation_path,
                        configuration_schema_version,
                        subscribed_event_types,
                        supports_replay,
                        supports_simulation,
                        supports_paper,
                        supports_shadow,
                        supports_live
                    )
                    VALUES (
                        'fed_value',
                        '1.0.0',
                        'pmrp.strategies.fed_value:Strategy',
                        1,
                        ARRAY['market.discovered', 'book.updated']::text[],
                        true,
                        true,
                        true,
                        true,
                        false
                    )
                    """
                )
            )
            definition_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT created_at IS NOT NULL
                        FROM pmrp_research.strategy_definitions
                        WHERE strategy_type = 'fed_value'
                          AND strategy_version = '1.0.0'
                        """
                    )
                )
            ).scalar_one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.strategy_instances (
                        strategy_id,
                        strategy_type,
                        strategy_version,
                        name,
                        environment,
                        state,
                        configuration_version,
                        configuration_hash,
                        capital_allocation_amount,
                        capital_allocation_currency,
                        health_status,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        'strat_fed_value_v1',
                        'fed_value',
                        '1.0.0',
                        'Fed value shadow',
                        'shadow',
                        'running',
                        1,
                        'sha256:strategy-config',
                        1000.000000000000000000,
                        'USD',
                        'healthy',
                        '2026-07-29T12:00:00Z',
                        '2026-07-29T12:00:00Z'
                    )
                    """
                )
            )
            strategy_instance = (
                await connection.execute(
                    text(
                        """
                        SELECT aggregate_version, capital_allocation_amount
                        FROM pmrp_research.strategy_instances
                        WHERE strategy_id = 'strat_fed_value_v1'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.strategy_configurations (
                        strategy_id,
                        configuration_version,
                        effective_at,
                        configuration,
                        configuration_hash,
                        created_by
                    )
                    VALUES (
                        'strat_fed_value_v1',
                        1,
                        '2026-07-29T12:00:00Z',
                        '{"threshold": "0.03"}'::jsonb,
                        'sha256:strategy-config',
                        'operator'
                    )
                    """
                )
            )
            strategy_configuration = (
                await connection.execute(
                    text(
                        """
                        SELECT approval_required, configuration ? 'threshold'
                        FROM pmrp_research.strategy_configurations
                        WHERE strategy_id = 'strat_fed_value_v1'
                          AND configuration_version = 1
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.model_artifacts (
                        model_id,
                        model_version,
                        model_name,
                        artifact_uri,
                        artifact_checksum,
                        training_dataset_id,
                        training_dataset_checksum,
                        training_code_commit,
                        dependency_lock_hash,
                        feature_schema_version,
                        target_definition,
                        trained_at,
                        random_seed,
                        evaluation_metrics,
                        approval_status
                    )
                    VALUES (
                        'mdl_fed_probability',
                        '1.0.0',
                        'Fed probability model',
                        'artifact://models/fed-probability/1.0.0',
                        'sha256:model-artifact',
                        'dataset_fed_2026_07',
                        'sha256:dataset',
                        '0123456789abcdef',
                        'sha256:uv-lock',
                        'features-v1',
                        'binary-resolution-probability',
                        '2026-07-29T12:00:00Z',
                        42,
                        '{"brier": "0.12"}'::jsonb,
                        'approved'
                    )
                    """
                )
            )
            model_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT created_at IS NOT NULL, evaluation_metrics ? 'brier'
                        FROM pmrp_research.model_artifacts
                        WHERE model_id = 'mdl_fed_probability'
                          AND model_version = '1.0.0'
                        """
                    )
                )
            ).one()
            return (
                definition_table_exists,
                definition_primary_key_columns,
                bool(definition_inserted),
                instance_table_exists,
                instance_primary_key_columns,
                instance_foreign_key_names,
                instance_index_names,
                int(strategy_instance[0]),
                str(strategy_instance[1]),
                configuration_table_exists,
                configuration_primary_key_columns,
                configuration_foreign_key_names,
                configuration_unique_constraint_names,
                bool(strategy_configuration[0]),
                bool(strategy_configuration[1]),
                model_primary_key_columns,
                model_index_names,
                model_approval_index_descending,
                model_table_exists and bool(model_inserted[0]) and bool(model_inserted[1]),
            )
    finally:
        await engine.dispose()


async def _assert_strategy_model_metadata_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.strategy_instances (
            strategy_id,
            strategy_type,
            strategy_version,
            name,
            environment,
            state,
            configuration_version,
            configuration_hash,
            health_status,
            created_at,
            updated_at
        )
        VALUES (
            'strat_missing_definition',
            'missing',
            '1.0.0',
            'Missing definition',
            'shadow',
            'stopped',
            1,
            'sha256:missing-config',
            'unknown',
            '2026-07-29T12:00:00Z',
            '2026-07-29T12:00:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.strategy_configurations (
            strategy_id,
            configuration_version,
            effective_at,
            configuration,
            configuration_hash,
            created_by
        )
        VALUES (
            'strat_fed_value_v1',
            2,
            '2026-07-29T12:01:00Z',
            '{"threshold": "0.04"}'::jsonb,
            'sha256:strategy-config',
            'operator'
        )
        """
    )


async def _signals_features_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
    str,
    str,
    bool,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            signal_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="signals",
            )
            signal_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.signals",
            )
            signal_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_research.signals",
            )
            signal_partitioned = await _partitioned_table_exists(
                connection,
                "pmrp_research.signals",
            )
            signal_index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="signals",
                expected_names=("ix_signals__market_time", "ix_signals__strategy_time"),
            )
            signal_indexes_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT bool_and(indexdef LIKE '%generated_at DESC%')
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_research'
                              AND tablename = 'signals'
                              AND indexname IN (
                                  'ix_signals__market_time',
                                  'ix_signals__strategy_time'
                              )
                            """
                        )
                    )
                ).scalar_one()
            )
            feature_snapshot_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="feature_snapshots",
            )
            feature_snapshot_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.feature_snapshots",
            )
            feature_snapshot_partitioned = await _partitioned_table_exists(
                connection,
                "pmrp_research.feature_snapshots",
            )
            feature_snapshot_index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="feature_snapshots",
                expected_names=("ix_feature_snapshots__market_time",),
            )
            feature_snapshot_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%observed_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_research'
                              AND tablename = 'feature_snapshots'
                              AND indexname = 'ix_feature_snapshots__market_time'
                            """
                        )
                    )
                ).scalar_one()
            )

            await _create_signal_test_partition(connection)
            await _create_feature_snapshot_test_partition(connection)
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.signals (
                        generated_at,
                        signal_id,
                        strategy_id,
                        market_id,
                        contract_id,
                        outcome_id,
                        signal_type,
                        direction,
                        strength,
                        fair_probability,
                        confidence,
                        valid_from,
                        valid_until,
                        model_id,
                        model_version,
                        feature_snapshot_id,
                        reason_code,
                        reason_text,
                        correlation_id,
                        source_event_id
                    )
                    VALUES (
                        '2026-07-29T12:06:00Z',
                        'sig_01j00000000000000000000001',
                        'strat_fed_value_v1',
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        'fair_value',
                        'buy',
                        0.050000000000000000,
                        0.620000000000000000,
                        0.900000000000000000,
                        '2026-07-29T12:06:00Z',
                        '2026-07-29T12:16:00Z',
                        'mdl_fed_probability',
                        '1.0.0',
                        'feat_01j00000000000000000000001',
                        'edge_above_threshold',
                        'Fair probability exceeds market implied price.',
                        'corr_01j00000000000000000000001',
                        'evt_01j00000000000000000000004'
                    )
                    """
                )
            )
            inserted_signal = (
                await connection.execute(
                    text(
                        """
                        SELECT strength, fair_probability, confidence
                        FROM pmrp_research.signals
                        WHERE signal_id = 'sig_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.feature_snapshots (
                        observed_at,
                        feature_snapshot_id,
                        market_id,
                        strategy_id,
                        generated_at,
                        schema_version,
                        calculation_version,
                        features,
                        source_event_ids,
                        payload_hash
                    )
                    VALUES (
                        '2026-07-29T12:06:00Z',
                        'feat_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'strat_fed_value_v1',
                        '2026-07-29T12:06:00.050000Z',
                        1,
                        'calc-v1',
                        '{"values": [{"name": "best_bid", "value_decimal": "0.57"}]}'::jsonb,
                        ARRAY['evt_01j00000000000000000000004']::text[],
                        'sha256:feature-snapshot'
                    )
                    """
                )
            )
            inserted_feature_snapshot = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            features ? 'values',
                            source_event_ids = ARRAY['evt_01j00000000000000000000004']::text[],
                            payload_hash
                        FROM pmrp_research.feature_snapshots
                        WHERE feature_snapshot_id = 'feat_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                signal_table_exists,
                signal_primary_key_columns,
                signal_check_constraint_names,
                signal_partitioned,
                signal_index_names,
                signal_indexes_descending,
                str(inserted_signal[0]),
                str(inserted_signal[1]),
                str(inserted_signal[2]),
                feature_snapshot_table_exists,
                feature_snapshot_primary_key_columns,
                feature_snapshot_partitioned,
                feature_snapshot_index_names,
                feature_snapshot_index_descending,
                bool(inserted_feature_snapshot[0])
                and bool(inserted_feature_snapshot[1])
                and inserted_feature_snapshot[2] == "sha256:feature-snapshot",
            )
    finally:
        await engine.dispose()


async def _assert_signals_features_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.signals (
            generated_at,
            signal_id,
            strategy_id,
            market_id,
            signal_type,
            direction,
            fair_probability,
            valid_from,
            reason_code,
            correlation_id
        )
        VALUES (
            '2026-07-29T12:07:00Z',
            'sig_01j00000000000000000000002',
            'strat_fed_value_v1',
            'mkt_01j00000000000000000000001',
            'fair_value',
            'buy',
            1.010000000000000000,
            '2026-07-29T12:07:00Z',
            'invalid_probability',
            'corr_01j00000000000000000000001'
        )
        """
    )


async def _order_storage_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    tuple[str, ...],
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    int,
    str,
    str,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            intent_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_execution",
                table_name="order_intents",
            )
            intent_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_execution.order_intents",
            )
            intent_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_execution.order_intents",
            )
            intent_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_execution.order_intents",
                constraint_type="u",
            )
            intent_index_names = await _index_names(
                connection,
                schema_name="pmrp_execution",
                table_name="order_intents",
                expected_names=("ix_order_intents__strategy_time",),
            )
            intent_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%created_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_execution'
                              AND tablename = 'order_intents'
                              AND indexname = 'ix_order_intents__strategy_time'
                            """
                        )
                    )
                ).scalar_one()
            )
            order_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_execution",
                table_name="orders",
            )
            order_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_execution.orders",
            )
            order_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_execution.orders",
            )
            order_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_execution.orders",
                constraint_type="u",
            )
            order_index_names = await _index_names(
                connection,
                schema_name="pmrp_execution",
                table_name="orders",
                expected_names=(
                    "ix_orders__account_status",
                    "ix_orders__active",
                    "ix_orders__strategy_created",
                ),
            )
            order_strategy_index_partial = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%WHERE (strategy_id IS NOT NULL)%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_execution'
                              AND tablename = 'orders'
                              AND indexname = 'ix_orders__strategy_created'
                            """
                        )
                    )
                ).scalar_one()
            )
            order_active_index_partial = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%WHERE (status = ANY%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_execution'
                              AND tablename = 'orders'
                              AND indexname = 'ix_orders__active'
                            """
                        )
                    )
                ).scalar_one()
            )
            transition_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_execution",
                table_name="order_state_transitions",
            )
            transition_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_execution.order_state_transitions",
            )
            transition_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_execution.order_state_transitions",
                constraint_type="f",
            )
            transition_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_execution.order_state_transitions",
                constraint_type="u",
            )
            transition_index_names = await _index_names(
                connection,
                schema_name="pmrp_execution",
                table_name="order_state_transitions",
                expected_names=("ix_order_transitions__order_time",),
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_execution.order_intents (
                        intent_id,
                        strategy_id,
                        market_id,
                        contract_id,
                        outcome_id,
                        side,
                        quantity,
                        limit_price,
                        order_type,
                        time_in_force,
                        post_only,
                        reduce_only,
                        urgency,
                        created_at,
                        expires_at,
                        signal_ids,
                        correlation_id,
                        idempotency_key,
                        payload_hash
                    )
                    VALUES (
                        'intent_01j00000000000000000000001',
                        'strat_fed_value_v1',
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        'buy',
                        10.000000000000000000,
                        0.420000000000000000,
                        'limit',
                        'gtc',
                        false,
                        false,
                        0.800000000000000000,
                        '2026-07-29T12:08:00Z',
                        '2026-07-29T12:18:00Z',
                        ARRAY['sig_01j00000000000000000000001']::text[],
                        'corr_01j00000000000000000000001',
                        'intent-key-1',
                        'sha256:order-intent'
                    )
                    """
                )
            )
            inserted_intent = (
                await connection.execute(
                    text(
                        """
                        SELECT signal_ids, quantity
                        FROM pmrp_execution.order_intents
                        WHERE intent_id = 'intent_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_execution.orders (
                        order_id,
                        intent_id,
                        strategy_id,
                        exchange,
                        account_id,
                        market_id,
                        contract_id,
                        outcome_id,
                        side,
                        quantity,
                        remaining_quantity,
                        limit_price,
                        order_type,
                        time_in_force,
                        post_only,
                        reduce_only,
                        status,
                        client_order_id,
                        exchange_order_id,
                        created_at,
                        last_updated_at
                    )
                    VALUES (
                        'ord_01j00000000000000000000001',
                        'intent_01j00000000000000000000001',
                        'strat_fed_value_v1',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        'buy',
                        10.000000000000000000,
                        10.000000000000000000,
                        0.420000000000000000,
                        'limit',
                        'gtc',
                        false,
                        false,
                        'created',
                        'client-order-1',
                        'exchange-order-1',
                        '2026-07-29T12:08:00Z',
                        '2026-07-29T12:08:00Z'
                    )
                    """
                )
            )
            inserted_order = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            aggregate_version,
                            quantity,
                            filled_quantity,
                            remaining_quantity
                        FROM pmrp_execution.orders
                        WHERE order_id = 'ord_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_execution.order_state_transitions (
                        transition_id,
                        order_id,
                        previous_status,
                        current_status,
                        occurred_at,
                        source_event_id,
                        reason_code,
                        aggregate_version_before,
                        aggregate_version_after
                    )
                    VALUES (
                        'transition_01j00000000000000000000001',
                        'ord_01j00000000000000000000001',
                        NULL,
                        'created',
                        '2026-07-29T12:08:00Z',
                        'evt_01j00000000000000000000005',
                        'intent_created',
                        0,
                        1
                    )
                    """
                )
            )
            inserted_transition = (
                await connection.execute(
                    text(
                        """
                        SELECT created_at IS NOT NULL, current_status = 'created'
                        FROM pmrp_execution.order_state_transitions
                        WHERE transition_id = 'transition_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                intent_table_exists,
                intent_primary_key_columns,
                intent_check_constraint_names,
                intent_unique_constraint_names,
                intent_index_names,
                intent_index_descending,
                tuple(str(signal_id) for signal_id in inserted_intent[0]),
                _numeric_18_text(inserted_intent[1]),
                order_table_exists,
                order_primary_key_columns,
                order_check_constraint_names,
                order_unique_constraint_names,
                order_index_names,
                order_strategy_index_partial,
                order_active_index_partial,
                int(inserted_order[0]),
                _numeric_18_text(inserted_order[1]),
                _numeric_18_text(inserted_order[2]),
                _numeric_18_text(inserted_order[3]),
                transition_table_exists,
                transition_primary_key_columns,
                transition_foreign_key_names,
                transition_unique_constraint_names,
                transition_index_names,
                bool(inserted_transition[0]),
                bool(inserted_transition[1]),
            )
    finally:
        await engine.dispose()


async def _assert_atomic_order_claim_and_history() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    occurred = datetime(2026, 7, 29, 12, tzinfo=UTC)
    states = (
        OrderStatus.CREATED,
        OrderStatus.RISK_PENDING,
        OrderStatus.APPROVED,
        OrderStatus.SUBMITTING,
        OrderStatus.SUBMITTED,
        OrderStatus.ACCEPTED,
        OrderStatus.FILLED,
    )
    order = Order(
        order_id="ord_atomic_history",
        exchange="kalshi",
        account_id="acct_paper_history",
        market_id="mkt_paper_history",
        contract_id="ctr_paper_history",
        outcome_id="out_yes",
        side=Side.BUY,
        quantity="1",
        filled_quantity="1",
        remaining_quantity="0",
        limit_price="0.50",
        average_fill_price="0.40",
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.IOC,
        post_only=False,
        reduce_only=False,
        status=OrderStatus.FILLED,
        client_order_id="atomic-history",
        created_at=occurred,
        last_updated_at=occurred,
        aggregate_version=len(states),
    )
    rival = order.model_copy(update={"average_fill_price": Decimal("0.42")})
    history = tuple(
        OrderStateTransition(
            transition_id=f"transition_atomic_order_history_{index}",
            order_id=order.order_id,
            previous_status=states[index - 1] if index else None,
            current_status=state,
            occurred_at=occurred,
            source_event_id=EventId(f"evt_atomic_order_history_{index}"),
            aggregate_version_before=index,
            aggregate_version_after=index + 1,
        )
        for index, state in enumerate(states)
    )

    second_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def claim(candidate: Order) -> bool:
        async with session_factory() as session:
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            second_pid.set_result(pid)
            claimed = await OrderRepository(session).claim(candidate, history)
            if claimed:
                await session.commit()
            return claimed

    try:
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.orders.claim(order, history)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.orders.get(order.order_id) is None
            assert await unit.orders.list_history(order.order_id) == ()
        async with asyncio.TaskGroup() as tasks, session_factory() as winner:
            winner_pid = await winner.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(winner_pid, int)
            assert await OrderRepository(winner).claim(order, history)
            contender = tasks.create_task(claim(rival))
            rival_pid = await asyncio.wait_for(second_pid, timeout=5)
            async with engine.connect() as observer, asyncio.timeout(5):
                for _ in range(500):
                    blocked = await observer.scalar(
                        text(
                            "SELECT CAST(:winner AS integer) = "
                            "ANY(pg_blocking_pids(CAST(:rival AS integer)))"
                        ),
                        {"winner": winner_pid, "rival": rival_pid},
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("PostgreSQL did not report a blocked rival order claim")
            await winner.commit()
        assert not contender.result()
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.orders.get(order.order_id) == order
            assert await unit.orders.list_history(order.order_id) == history
    finally:
        await engine.dispose()


async def _assert_order_storage_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.order_intents (
            intent_id,
            strategy_id,
            market_id,
            contract_id,
            outcome_id,
            side,
            quantity,
            order_type,
            time_in_force,
            post_only,
            reduce_only,
            created_at,
            correlation_id,
            idempotency_key,
            payload_hash
        )
        VALUES (
            'intent_01j00000000000000000000002',
            'strat_fed_value_v1',
            'mkt_01j00000000000000000000001',
            'ctr_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            'buy',
            1.000000000000000000,
            'limit',
            'gtc',
            false,
            false,
            '2026-07-29T12:09:00Z',
            'corr_01j00000000000000000000001',
            'intent-key-2',
            'sha256:order-intent-invalid'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.order_intents (
            intent_id,
            strategy_id,
            market_id,
            contract_id,
            outcome_id,
            side,
            quantity,
            limit_price,
            order_type,
            time_in_force,
            post_only,
            reduce_only,
            created_at,
            correlation_id,
            idempotency_key,
            payload_hash
        )
        VALUES (
            'intent_01j00000000000000000000003',
            'strat_fed_value_v1',
            'mkt_01j00000000000000000000001',
            'ctr_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            'buy',
            1.000000000000000000,
            0.420000000000000000,
            'limit',
            'gtc',
            false,
            false,
            '2026-07-29T12:09:00Z',
            'corr_01j00000000000000000000001',
            'intent-key-1',
            'sha256:order-intent-duplicate'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.orders (
            order_id,
            exchange,
            account_id,
            market_id,
            contract_id,
            outcome_id,
            side,
            quantity,
            filled_quantity,
            remaining_quantity,
            order_type,
            time_in_force,
            post_only,
            reduce_only,
            status,
            client_order_id,
            created_at,
            last_updated_at
        )
        VALUES (
            'ord_01j00000000000000000000002',
            'kalshi',
            'acct_01j00000000000000000000001',
            'mkt_01j00000000000000000000001',
            'ctr_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            'buy',
            10.000000000000000000,
            2.000000000000000000,
            7.000000000000000000,
            'limit',
            'gtc',
            false,
            false,
            'created',
            'client-order-2',
            '2026-07-29T12:09:00Z',
            '2026-07-29T12:09:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.order_state_transitions (
            transition_id,
            order_id,
            current_status,
            occurred_at,
            source_event_id,
            aggregate_version_before,
            aggregate_version_after
        )
        VALUES (
            'transition_01j00000000000000000000002',
            'ord_missing',
            'created',
            '2026-07-29T12:09:00Z',
            'evt_01j00000000000000000000005',
            0,
            1
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.order_state_transitions (
            transition_id,
            order_id,
            current_status,
            occurred_at,
            source_event_id,
            aggregate_version_before,
            aggregate_version_after
        )
        VALUES (
            'transition_01j00000000000000000000003',
            'ord_01j00000000000000000000001',
            'accepted',
            '2026-07-29T12:10:00Z',
            'evt_01j00000000000000000000006',
            1,
            1
        )
        """
    )


async def _fills_registry_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
    str,
    str,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            fill_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_execution",
                table_name="fills",
            )
            fill_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_execution.fills",
            )
            fill_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_execution.fills",
            )
            fill_partitioned = await _partitioned_table_exists(
                connection,
                "pmrp_execution.fills",
            )
            fill_index_names = await _index_names(
                connection,
                schema_name="pmrp_execution",
                table_name="fills",
                expected_names=("ix_fills__account_time", "ix_fills__order_time"),
            )
            fill_account_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%exchange_occurred_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_execution'
                              AND tablename = 'fills'
                              AND indexname = 'ix_fills__account_time'
                            """
                        )
                    )
                ).scalar_one()
            )
            fill_id_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_execution",
                table_name="fill_ids",
            )
            fill_id_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_execution.fill_ids",
            )
            fill_id_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_execution.fill_ids",
                constraint_type="u",
            )

            await _create_fill_test_partition(connection)
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_execution.fills (
                        exchange_occurred_at,
                        fill_id,
                        exchange_fill_id,
                        order_id,
                        exchange_order_id,
                        client_order_id,
                        exchange,
                        account_id,
                        market_id,
                        contract_id,
                        outcome_id,
                        side,
                        price,
                        quantity,
                        liquidity_role,
                        fee_amount,
                        fee_currency,
                        rebate_amount,
                        rebate_currency,
                        received_at,
                        trade_id,
                        source_event_id
                    )
                    VALUES (
                        '2026-07-29T12:11:00Z',
                        'fill_01j00000000000000000000001',
                        'exchange-fill-1',
                        'ord_01j00000000000000000000001',
                        'exchange-order-1',
                        'client-order-1',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        'buy',
                        0.420000000000000000,
                        2.500000000000000000,
                        'taker',
                        0.010000000000000000,
                        'USD',
                        0.005000000000000000,
                        'USD',
                        '2026-07-29T12:11:00.100000Z',
                        'trd_01j00000000000000000000001',
                        'evt_01j00000000000000000000007'
                    )
                    """
                )
            )
            inserted_fill = (
                await connection.execute(
                    text(
                        """
                        SELECT price, quantity, fee_amount, rebate_amount
                        FROM pmrp_execution.fills
                        WHERE fill_id = 'fill_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_execution.fill_ids (
                        exchange,
                        account_id,
                        exchange_fill_id,
                        fill_id,
                        exchange_occurred_at
                    )
                    VALUES (
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'exchange-fill-1',
                        'fill_01j00000000000000000000001',
                        '2026-07-29T12:11:00Z'
                    )
                    """
                )
            )
            inserted_fill_id = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT created_at IS NOT NULL
                            FROM pmrp_execution.fill_ids
                            WHERE exchange = 'kalshi'
                              AND account_id = 'acct_01j00000000000000000000001'
                              AND exchange_fill_id = 'exchange-fill-1'
                            """
                        )
                    )
                ).scalar_one()
            )
            return (
                fill_table_exists,
                fill_primary_key_columns,
                fill_check_constraint_names,
                fill_partitioned,
                fill_index_names,
                fill_account_index_descending,
                _numeric_18_text(inserted_fill[0]),
                _numeric_18_text(inserted_fill[1]),
                _numeric_18_text(inserted_fill[2]),
                _numeric_18_text(inserted_fill[3]),
                fill_id_table_exists,
                fill_id_primary_key_columns,
                fill_id_unique_constraint_names,
                inserted_fill_id,
            )
    finally:
        await engine.dispose()


async def _assert_fills_registry_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.fills (
            exchange_occurred_at,
            fill_id,
            exchange_fill_id,
            order_id,
            client_order_id,
            exchange,
            account_id,
            market_id,
            contract_id,
            outcome_id,
            side,
            price,
            quantity,
            liquidity_role,
            received_at,
            source_event_id
        )
        VALUES (
            '2026-07-29T12:12:00Z',
            'fill_01j00000000000000000000002',
            'exchange-fill-invalid',
            'ord_01j00000000000000000000001',
            'client-order-1',
            'kalshi',
            'acct_01j00000000000000000000001',
            'mkt_01j00000000000000000000001',
            'ctr_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            'buy',
            0.420000000000000000,
            0.000000000000000000,
            'taker',
            '2026-07-29T12:12:00.100000Z',
            'evt_01j00000000000000000000007'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_execution.fill_ids (
            exchange,
            account_id,
            exchange_fill_id,
            fill_id,
            exchange_occurred_at
        )
        VALUES (
            'kalshi',
            'acct_01j00000000000000000000001',
            'exchange-fill-duplicate',
            'fill_01j00000000000000000000001',
            '2026-07-29T12:12:00Z'
        )
        """
    )


async def _assert_fill_id_repository_claims() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    fill = _repository_fill("claim")
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            assert await FillIdRepository(session).claim(fill)
            await session.rollback()

            repository = FillIdRepository(session)
            assert await repository.claim(fill)
            await session.commit()

        async with session_factory() as session:
            repository = FillIdRepository(session)
            assert not await repository.claim(fill)
            other_account = fill.model_copy(
                update={
                    "account_id": AccountId("acct_repository_other"),
                    "fill_id": FillId("fill_repository_other"),
                }
            )
            assert await repository.claim(other_account)
            collision = fill.model_copy(update={"exchange_fill_id": "exchange_fill_collision"})
            with pytest.raises(DuplicateRecordError):
                await repository.claim(collision)
    finally:
        await engine.dispose()


async def _assert_fill_repository_appends_once() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    fill = _repository_fill("append")
    event_id = EventId("evt_fill_repository")
    key = {
        "exchange": fill.exchange,
        "account_id": fill.account_id,
        "exchange_fill_id": fill.exchange_fill_id,
    }
    session_factory = create_session_factory(engine)
    try:
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit_of_work:
            repository = unit_of_work.fills
            assert await repository.get_by_exchange_key(**key) is None
            too_precise = fill.model_copy(update={"price": Decimal("0.4500000000000000001")})
            with pytest.raises(InvariantViolationError, match="exceeds database scale"):
                await repository.add_once(too_precise, source_event_id=event_id)
            too_large = fill.model_copy(update={"quantity": Decimal("1e20")})
            with pytest.raises(InvariantViolationError, match="exceeds database precision"):
                await repository.add_once(too_large, source_event_id=event_id)

            out_of_partition = fill.model_copy(
                update={"exchange_occurred_at": datetime(2000, 1, 1, tzinfo=UTC)}
            )
            with pytest.raises(StorageError):
                await repository.add_once(out_of_partition, source_event_id=event_id)
            await unit_of_work.rollback()

        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit_of_work:
            assert await unit_of_work.fills.add_once(fill, source_event_id=event_id)
            await unit_of_work.commit()

        async with session_factory() as session:
            repository = FillRepository(session)
            assert not await repository.add_once(
                fill, source_event_id=EventId("evt_fill_duplicate")
            )
            assert await repository.get_by_exchange_key(**key) == FillRecord(fill, event_id)
            with pytest.raises(InvariantViolationError, match="no matching canonical fill"):
                await repository.get_by_exchange_key(
                    exchange=fill.exchange,
                    account_id=fill.account_id,
                    exchange_fill_id=_repository_fill("claim").exchange_fill_id,
                )
            row = (
                await session.scalars(select(FillRow).where(FillRow.fill_id == str(fill.fill_id)))
            ).one()
            assert row.price == fill.price
            assert row.quantity == fill.quantity
            assert row.fee_amount == Decimal("0.01")
            assert row.fee_currency == "USD"
            assert row.rebate_amount is None
            assert row.rebate_currency is None
            assert row.source_event_id == event_id
    finally:
        await engine.dispose()


def _repository_fill(suffix: str) -> Fill:
    occurred_at = datetime(2026, 7, 29, 12, tzinfo=UTC)
    return Fill(
        fill_id=FillId(f"fill_repository_{suffix}"),
        exchange_fill_id=f"exchange_fill_repository_{suffix}",
        order_id="ord_repository_fill",
        client_order_id="client_repository_fill",
        exchange="kalshi",
        account_id=AccountId("acct_repository_fill"),
        market_id="mkt_repository_fill",
        contract_id="ctr_repository_fill",
        outcome_id="out_yes",
        side=Side.BUY,
        price=Decimal("0.45"),
        quantity=Decimal("2"),
        liquidity_role=LiquidityRole.UNKNOWN,
        fee=Money(amount=Decimal("0.01"), currency="USD"),
        exchange_occurred_at=occurred_at,
        received_at=occurred_at,
    )


async def _portfolio_storage_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    int,
    str,
    str,
    str,
    str,
    str,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    int,
    str,
    str,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    str,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            position_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_portfolio",
                table_name="positions",
            )
            position_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_portfolio.positions",
            )
            position_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_portfolio.positions",
                constraint_type="u",
            )
            position_index_names = await _index_names(
                connection,
                schema_name="pmrp_portfolio",
                table_name="positions",
                expected_names=("ix_positions__account_market",),
            )
            cash_balance_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_portfolio",
                table_name="cash_balances",
            )
            cash_balance_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_portfolio.cash_balances",
            )
            cash_balance_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_portfolio.cash_balances",
                constraint_type="u",
            )
            cash_balance_check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_portfolio.cash_balances",
            )
            journal_entry_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_portfolio",
                table_name="journal_entries",
            )
            journal_entry_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_portfolio.journal_entries",
            )
            journal_entry_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_portfolio.journal_entries",
                constraint_type="u",
            )
            journal_entry_index_names = await _index_names(
                connection,
                schema_name="pmrp_portfolio",
                table_name="journal_entries",
                expected_names=("ix_journal_entries__reference",),
            )
            journal_line_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_portfolio",
                table_name="journal_lines",
            )
            journal_line_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_portfolio.journal_lines",
            )
            journal_line_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_portfolio.journal_lines",
                constraint_type="f",
            )
            journal_line_index_names = await _index_names(
                connection,
                schema_name="pmrp_portfolio",
                table_name="journal_lines",
                expected_names=("ix_journal_lines__account_currency",),
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.positions (
                        position_id,
                        exchange,
                        account_id,
                        market_id,
                        contract_id,
                        outcome_id,
                        quantity,
                        average_entry_price,
                        currency,
                        opened_at,
                        last_updated_at
                    )
                    VALUES (
                        'pos_01j00000000000000000000001',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'ctr_01j00000000000000000000001',
                        'out_01j00000000000000000000001',
                        5.000000000000000000,
                        0.420000000000000000,
                        'USD',
                        '2026-07-29T12:13:00Z',
                        '2026-07-29T12:13:00Z'
                    )
                    """
                )
            )
            inserted_position = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            aggregate_version,
                            quantity,
                            average_entry_price,
                            realized_pnl_amount,
                            unrealized_pnl_amount,
                            fees_paid_amount,
                            rebates_received_amount
                        FROM pmrp_portfolio.positions
                        WHERE position_id = 'pos_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.cash_balances (
                        balance_id,
                        exchange,
                        account_id,
                        currency,
                        available,
                        reserved,
                        total,
                        captured_at
                    )
                    VALUES (
                        'bal_01j00000000000000000000001',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'USD',
                        990.000000000000000000,
                        10.000000000000000000,
                        1000.000000000000000000,
                        '2026-07-29T12:13:00Z'
                    )
                    """
                )
            )
            inserted_cash_balance = (
                await connection.execute(
                    text(
                        """
                        SELECT aggregate_version, available, reserved, total
                        FROM pmrp_portfolio.cash_balances
                        WHERE balance_id = 'bal_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.journal_entries (
                        journal_entry_id,
                        occurred_at,
                        source_event_id,
                        reference_type,
                        reference_id,
                        description
                    )
                    VALUES (
                        'journal_01j00000000000000000000001',
                        '2026-07-29T12:13:00Z',
                        'evt_01j00000000000000000000008',
                        'fill',
                        'fill_01j00000000000000000000001',
                        'Record fill accounting lines'
                    )
                    """
                )
            )
            inserted_journal_entry_created_at = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT created_at IS NOT NULL
                            FROM pmrp_portfolio.journal_entries
                            WHERE journal_entry_id = 'journal_01j00000000000000000000001'
                            """
                        )
                    )
                ).scalar_one()
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.journal_lines (
                        journal_entry_id,
                        line_number,
                        account_code,
                        amount,
                        currency,
                        description
                    )
                    VALUES
                    (
                        'journal_01j00000000000000000000001',
                        1,
                        'contracts',
                        2.100000000000000000,
                        'USD',
                        'Increase contract asset'
                    ),
                    (
                        'journal_01j00000000000000000000001',
                        2,
                        'cash',
                        -2.100000000000000000,
                        'USD',
                        'Decrease cash'
                    )
                    """
                )
            )
            inserted_journal_lines = (
                await connection.execute(
                    text(
                        """
                        SELECT amount
                        FROM pmrp_portfolio.journal_lines
                        WHERE journal_entry_id = 'journal_01j00000000000000000000001'
                        ORDER BY line_number
                        """
                    )
                )
            ).all()
            return (
                position_table_exists,
                position_primary_key_columns,
                position_unique_constraint_names,
                position_index_names,
                int(inserted_position[0]),
                _numeric_18_text(inserted_position[1]),
                _numeric_18_text(inserted_position[2]),
                _numeric_18_text(inserted_position[3]),
                _numeric_18_text(inserted_position[4]),
                _numeric_18_text(inserted_position[5]),
                _numeric_18_text(inserted_position[6]),
                cash_balance_table_exists,
                cash_balance_primary_key_columns,
                cash_balance_unique_constraint_names,
                cash_balance_check_constraint_names,
                int(inserted_cash_balance[0]),
                _numeric_18_text(inserted_cash_balance[1]),
                _numeric_18_text(inserted_cash_balance[2]),
                _numeric_18_text(inserted_cash_balance[3]),
                journal_entry_table_exists,
                journal_entry_primary_key_columns,
                journal_entry_unique_constraint_names,
                journal_entry_index_names,
                inserted_journal_entry_created_at,
                journal_line_table_exists,
                journal_line_primary_key_columns,
                journal_line_foreign_key_names,
                journal_line_index_names,
                _numeric_18_text(inserted_journal_lines[0][0]),
                _numeric_18_text(inserted_journal_lines[1][0]),
            )
    finally:
        await engine.dispose()


async def _assert_v2_fill_journal_clears_cost() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    entries = []
    position = None
    for number, (side, quantity, price) in enumerate(
        (
            (Side.BUY, "1", "0.30"),
            (Side.BUY, "2", "0.20"),
            (Side.SELL, "1", "0.50"),
            (Side.SELL, "2", "0.50"),
        )
    ):
        fill = _repository_fill(f"journal_{number}").model_copy(
            update={"side": side, "quantity": Decimal(quantity), "price": Decimal(price)}
        )
        projection = apply_fill_to_position_v2(position, fill, currency="USD")
        position = projection.position
        entries.append(
            build_fill_journal_entry(
                fill=fill,
                projection=projection,
                source_event_id=EventId(f"evt_v2_fill_journal_{number}"),
                created_at=fill.received_at,
            )
        )
    try:
        async with session_factory() as session:
            await JournalEntryRepository(session).add_many(entries)
            await session.commit()
        async with session_factory() as session:
            repository = JournalEntryRepository(session)
            stored = []
            for entry in entries:
                durable = await repository.get(entry.journal_entry_id)
                assert durable == entry
                assert durable is not None
                assert sum(line.amount for line in durable.lines) == 0
                stored.append(durable)
            assert (
                sum(
                    line.amount
                    for entry in stored
                    for line in entry.lines
                    if line.account_code == ACCOUNT_POSITION_COST
                )
                == 0
            )
            partial = {line.account_code: line.amount for line in stored[2].lines}
            assert partial[ACCOUNT_POSITION_COST] == Decimal("-0.233333333333333333")
            assert partial[ACCOUNT_REALIZED_TRADING_PNL] == Decimal("-0.266666666666666667")
    finally:
        await engine.dispose()


async def _assert_v2_wide_fill_journal_round_trips() -> None:
    position = None
    for quantity, price in (("1e19", "0.5"), ("1", "0.500000000000000001")):
        buy = _repository_fill("journal_wide_buy").model_copy(
            update={"quantity": Decimal(quantity), "price": Decimal(price)}
        )
        position = apply_fill_to_position_v2(position, buy, currency="USD").position
    sell = _repository_fill("journal_wide_sell").model_copy(
        update={
            "side": Side.SELL,
            "quantity": Decimal("10000000000000000001"),
            "price": Decimal("0.5"),
            "fee": None,
        }
    )
    projection = apply_fill_to_position_v2(position, sell, currency="USD")
    entry = build_fill_journal_entry(
        fill=sell,
        projection=projection,
        source_event_id=EventId("evt_v2_fill_journal_wide"),
        created_at=sell.received_at,
    )
    assert next(
        line.amount for line in entry.lines if line.account_code == ACCOUNT_REALIZED_TRADING_PNL
    ) == Decimal("1e-18")
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            await JournalEntryRepository(session).add(entry)
            await session.commit()
        async with session_factory() as session:
            assert await JournalEntryRepository(session).get(entry.journal_entry_id) == entry
    finally:
        await engine.dispose()


async def _assert_paper_account_opening_funds() -> None:
    engine = create_database_engine(database_config_from_environment(os.environ, fallback_url=None))
    sessions = create_session_factory(engine)

    def transaction() -> SqlAlchemyPortfolioUnitOfWork:
        return SqlAlchemyPortfolioUnitOfWork(session_factory=sessions)

    clock = FrozenClock(datetime(2026, 7, 29, 12, tzinfo=UTC))
    bootstrap = PaperAccountBootstrap(
        transaction, EventFactory(clock=clock, registry=default_event_type_registry()), clock
    )
    seed = PaperAccountSeed(
        ExchangeName.KALSHI, AccountId("acct_opening_funds"), Money(amount="100.25", currency="USD")
    )
    append_outbox = OutboxMessageRepository.add_events

    async def append_then_fail(
        repository: OutboxMessageRepository, events: Iterable[CanonicalEventContract]
    ) -> None:
        await append_outbox(repository, events)
        raise RuntimeError("opening funds outbox failed")

    try:
        async with sessions.begin() as session:
            session.add(
                ExchangeAccountRow(
                    account_id=str(seed.account_id),
                    exchange=seed.exchange.value,
                    environment="paper",
                    enabled=True,
                )
            )
        with (
            patch.object(OutboxMessageRepository, "add_events", append_then_fail),
            pytest.raises(RuntimeError, match="opening funds outbox failed"),
        ):
            await bootstrap.open(seed)
        async with transaction() as unit:
            assert (
                await unit.cash_balances.get_by_account_currency(
                    exchange=seed.exchange.value,
                    account_id=seed.account_id,
                    currency=seed.opening_funds.currency,
                )
                is None
            )
        async with asyncio.TaskGroup() as group:
            first = group.create_task(bootstrap.open(seed))
            second = group.create_task(bootstrap.open(seed))
        assert first.result() == second.result()
        assert first.result().available == Decimal("100.25")
        with pytest.raises(InvariantViolationError, match="original funding"):
            await bootstrap.open(replace(seed, opening_funds=Money(amount="200", currency="USD")))
        assert await bootstrap.open(seed) == first.result()
        event_id = EventId(f"evt_paper_seed_{seed.fingerprint.removeprefix('sha256:')[:32]}")
        async with transaction() as unit:
            entry = await unit.journal_entries.get_by_source_event(event_id)
            assert entry is not None
            assert len(entry.lines) == 2
            assert sum(line.amount for line in entry.lines) == 0
    finally:
        await engine.dispose()


async def _clear_paper_seed_migration_fixture() -> None:
    engine = create_database_engine(database_config_from_environment(os.environ, fallback_url=None))
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM pmrp_portfolio.paper_account_seeds WHERE account_id = :account"),
                {"account": "acct_opening_funds"},
            )
    finally:
        await engine.dispose()


async def _assert_atomic_paper_execution_workflow() -> None:
    engine = create_database_engine(database_config_from_environment(os.environ, fallback_url=None))
    sessions = create_session_factory(engine)

    def transaction() -> SqlAlchemyPortfolioUnitOfWork:
        return SqlAlchemyPortfolioUnitOfWork(session_factory=sessions)

    template = _repository_fill("paper")
    now = template.received_at
    account = AccountId("acct_atomic_paper")
    clock = FrozenClock(now)
    factory = EventFactory(
        clock=clock,
        registry=default_event_type_registry(),
        identifier_generator=DeterministicEventIdentifierGenerator(event_counter=700),
    )
    order = ApprovedOrder(
        order_id="ord_atomic_paper",
        intent_id="intent_atomic_paper",
        strategy_id="strat_atomic_paper",
        risk_decision_id="risk_atomic_paper",
        exchange=template.exchange,
        account_id=account,
        market_id=template.market_id,
        contract_id=template.contract_id,
        outcome_id=template.outcome_id,
        side=Side.BUY,
        quantity=Decimal(3),
        limit_price=Decimal("0.5"),
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.IOC,
        approved_at=now - timedelta(seconds=1),
        post_only=False,
        reduce_only=False,
        client_order_id="client_atomic_paper",
        idempotency_key="atomic-paper-integration",
        correlation_id="corr_atomic_paper",
    )
    book = OrderBookSnapshot(
        market_id=order.market_id,
        contract_id=order.contract_id,
        exchange=order.exchange,
        received_at=order.approved_at,
        bids=(OrderBookLevel(price="0.3", quantity="1"),),
        asks=(OrderBookLevel(price="0.4", quantity="1"), OrderBookLevel(price="0.5", quantity="2")),
    )
    evidence = {
        MARKET_DATA_EVENT_ID_ATTRIBUTE: "evt_atomic_paper_book",
        MARKET_DATA_SNAPSHOT_HASH_ATTRIBUTE: canonical_sha256(book),
    }
    approval = RiskApprovedEvent(
        envelope=factory.create_envelope(
            event_type=RISK_APPROVED_EVENT_TYPE,
            producer="risk",
            occurred_at=order.approved_at,
            exchange=order.exchange,
            account_id=account,
            market_id=order.market_id,
            strategy_id=order.strategy_id,
            order_id=order.order_id,
            correlation_id=order.correlation_id,
            causation_id=EventId("evt_atomic_paper_risk_request"),
            attributes=evidence,
        ),
        decision=RiskDecision(
            risk_decision_id=order.risk_decision_id,
            intent_id=order.intent_id,
            status=RiskDecisionStatus.APPROVED,
            evaluated_at=order.approved_at,
            input_snapshot_id="snapshot_atomic_paper",
            rule_results=(
                RiskRuleResult(
                    rule_id="rule_atomic_paper",
                    rule_version="1",
                    passed=True,
                    reason_code="atomic_paper_passed",
                    evaluated_at=order.approved_at,
                ),
            ),
            approved_quantity=order.quantity,
            approved_limit_price=order.limit_price,
            configuration_hash="config-atomic-paper",
            correlation_id=order.correlation_id,
        ),
        approved_order=order,
    )
    gate = PaperRiskGate(
        PaperExecutionScope(
            ExchangeName.KALSHI,
            account,
            order.strategy_id,
            order.market_id,
            order.contract_id,
            order.outcome_id,
        )
    )
    workflow = PaperExecutionWorkflow(
        transaction,
        PaperFillPlanner(
            clock=clock,
            exchange=order.exchange,
            account_id=account,
            currency="USD",
            max_book_age=timedelta(seconds=5),
            fee_model=FeeTableModel.from_rules(FeeRule(order.exchange, LiquidityRole.TAKER)),
        ),
        PaperOrderLifecycle(factory),
        FillAccountingWorkflow(transaction, PortfolioEventFactory(factory), clock),
        gate,
    )
    plan = workflow.planner.plan(order, book, claimed_plan=None)
    keys = tuple(
        {
            "exchange": fill.exchange,
            "account_id": account,
            "exchange_fill_id": fill.exchange_fill_id,
        }
        for fill in plan.fills
    )
    append_outbox = OutboxMessageRepository.add_events
    position_key = {
        "exchange": order.exchange,
        "account_id": account,
        "contract_id": order.contract_id,
    }

    async def fail_on_last_fill(
        repository: OutboxMessageRepository, events: Iterable[CanonicalEventContract]
    ) -> None:
        batch = tuple(events)
        await append_outbox(repository, batch)
        if any(getattr(event, "fill", None) == plan.fills[-1] for event in batch):
            raise RuntimeError("second paper fill outbox failed")

    try:
        async with transaction() as unit:
            await unit.cash_balances.add(
                CashBalance(
                    balance_id="cash_atomic_paper",
                    exchange=order.exchange,
                    account_id=account,
                    currency="USD",
                    available=Decimal(10),
                    reserved=Decimal(0),
                    total=Decimal(10),
                    captured_at=order.approved_at,
                )
            )
            await unit.commit()

        with pytest.raises(SimulationInputError, match="requires an enabled simulated account"):
            await workflow.execute(approval, book)
        live_account = AccountId("acct_atomic_live_not_paper")
        async with sessions.begin() as session:
            session.add_all(
                (
                    ExchangeAccountRow(
                        account_id=str(account),
                        exchange=order.exchange,
                        environment="paper",
                        enabled=True,
                    ),
                    ExchangeAccountRow(
                        account_id=str(live_account),
                        exchange=order.exchange,
                        environment="live",
                        enabled=True,
                    ),
                )
            )
        async with transaction() as unit:
            assert not await unit.paper_accounts.lock_paper_account(
                account_id=live_account, exchange=ExchangeName.KALSHI
            )

        with pytest.raises(SimulationInputError, match="requires a persisted risk approval"):
            await workflow.execute(approval, book)
        switch = KillSwitchState(
            kill_switch_id="kill_atomic_paper_exchange",
            scope=KillSwitchScope.EXCHANGE,
            scope_id="xchg_kalshi",
            active=True,
            activated_at=now,
            activated_by="test_operator",
            activation_reason="exercise the production paper gate",
            version=0,
        )
        async with transaction() as unit:
            await unit.canonical_events.add_event(approval)
            await unit.kill_switches.add(switch)
            await unit.commit()
        with pytest.raises(SimulationInputError, match="book does not match the risk approval"):
            await workflow.execute(approval, book.model_copy(update={"is_valid": False}))
        with pytest.raises(
            SimulationInputError, match="durable kill switch blocks paper execution"
        ):
            await workflow.execute(approval, book)
        async with transaction() as unit:
            assert await unit.orders.get(order.order_id) is None
            await unit.kill_switches.release(
                switch.kill_switch_id,
                released_at=now + timedelta(seconds=1),
                released_by="test_operator",
                release_reason="resume authorized paper execution test",
            )
            await unit.commit()

        with (
            patch.object(OutboxMessageRepository, "add_events", fail_on_last_fill),
            pytest.raises(RuntimeError, match="second paper fill outbox failed"),
        ):
            await workflow.execute(approval, book)

        async with transaction() as unit:
            assert await unit.orders.get(order.order_id) is None
            assert not await unit.orders.list_history(order.order_id)
            assert await unit.positions.get_by_contract(**position_key) is None
            for key in keys:
                assert await unit.fills.get_by_exchange_key(**key) is None
            cash = await unit.cash_balances.get("cash_atomic_paper")
            assert cash is not None
            assert cash.available == Decimal(10)

        success = await workflow.execute(approval, book)
        duplicate = await workflow.execute(approval, book.model_copy(update={"is_valid": False}))
        assert success.applied
        assert not duplicate.applied
        assert success.order == duplicate.order
        assert success.order.status is OrderStatus.FILLED
        async with transaction() as unit:
            assert await unit.orders.get(order.order_id) == success.order
            history = await unit.orders.list_history(order.order_id)
            assert tuple(step.current_status for step in history[-2:]) == (
                OrderStatus.PARTIALLY_FILLED,
                OrderStatus.FILLED,
            )
            cash = await unit.cash_balances.get("cash_atomic_paper")
            assert cash is not None
            assert cash.available == Decimal("8.6")
            position = await unit.positions.get_by_contract(**position_key)
            assert isinstance(position, PositionV2)
            assert position.quantity == Decimal(3)
            assert position.carrying_cost.amount == Decimal("1.4")
            for fill, key in zip(plan.fills, keys, strict=True):
                record = await unit.fills.get_by_exchange_key(**key)
                assert record is not None
                assert record.fill == fill
                assert await unit.journal_entries.get_by_source_event(record.source_event_id)

        lock_attempted = asyncio.Event()
        lock_cash = CashBalanceRepository.get_by_account_currency_for_update
        later = now + timedelta(seconds=1)
        replay_clock = ReplayClock(starts_at=now, ends_at=later)

        async def observe_lock(
            repository: CashBalanceRepository,
            *,
            exchange: str,
            account_id: AccountId,
            currency: str,
        ) -> CashBalance | None:
            lock_attempted.set()
            return await lock_cash(
                repository, exchange=exchange, account_id=account_id, currency=currency
            )

        rival_order = ApprovedOrder.model_validate(
            {
                **order.model_dump(),
                "order_id": "ord_atomic_paper_rival",
                "intent_id": "intent_atomic_paper_rival",
                "risk_decision_id": "risk_atomic_paper_rival",
                "client_order_id": "client_atomic_paper_rival",
                "idempotency_key": "atomic-paper-rival",
            }
        )
        rival = RiskApprovedEvent(
            envelope=factory.create_envelope(
                event_type=RISK_APPROVED_EVENT_TYPE,
                producer="risk",
                occurred_at=order.approved_at,
                exchange=order.exchange,
                account_id=account,
                market_id=order.market_id,
                strategy_id=order.strategy_id,
                order_id=rival_order.order_id,
                correlation_id=order.correlation_id,
                causation_id=EventId("evt_atomic_paper_rival_risk_request"),
                attributes=evidence,
            ),
            decision=RiskDecision.model_validate(
                {
                    **approval.decision.model_dump(),
                    "intent_id": rival_order.intent_id,
                    "risk_decision_id": rival_order.risk_decision_id,
                }
            ),
            approved_order=rival_order,
        )
        async with transaction() as unit:
            await unit.canonical_events.add_event(rival)
            await unit.commit()

        competing = replace(
            workflow,
            planner=replace(workflow.planner, clock=replay_clock),
            accounting=replace(
                workflow.accounting,
                clock=replay_clock,
                event_factory=PortfolioEventFactory(
                    EventFactory(
                        clock=replay_clock,
                        registry=default_event_type_registry(),
                        identifier_generator=DeterministicEventIdentifierGenerator(
                            event_counter=900
                        ),
                    )
                ),
            ),
        )
        async with asyncio.TaskGroup() as tasks, transaction() as holder:
            assert await lock_cash(
                holder.cash_balances, exchange=order.exchange, account_id=account, currency="USD"
            )
            with patch.object(
                CashBalanceRepository, "get_by_account_currency_for_update", observe_lock
            ):
                waiting_order = tasks.create_task(competing.execute(rival, book))
                await asyncio.wait_for(lock_attempted.wait(), timeout=5)
            replay_clock.advance_to(later)
            current = await holder.cash_balances.get_record("cash_atomic_paper")
            assert current is not None
            await holder.cash_balances.save(
                current.balance.model_copy(update={"captured_at": later}),
                expected_version=current.aggregate_version,
            )
            await holder.commit()
        assert waiting_order.result().applied
        assert waiting_order.result().order.accepted_at == later
    finally:
        await engine.dispose()


async def _assert_atomic_fill_accounting_workflow() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    fill = _repository_fill("atomic")
    source = EventId("evt_atomic_fill")
    clock = FrozenClock(fill.received_at)
    workflow = FillAccountingWorkflow(
        unit_of_work_factory=lambda: SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory),
        event_factory=PortfolioEventFactory(
            EventFactory(
                clock=clock,
                registry=default_event_type_registry(),
                identifier_generator=DeterministicEventIdentifierGenerator(),
            )
        ),
        clock=clock,
    )
    second = _repository_fill("atomic_second").model_copy(
        update={"contract_id": ContractId("ctr_atomic_second")}
    )
    initial_cash = Decimal("10000000000000000000.000000000000000001")
    outbox_failure = EventId("evt_atomic_outbox_failure")
    append_outbox = OutboxMessageRepository.add_events

    async def append_then_fail(
        repository: OutboxMessageRepository, events: Iterable[CanonicalEventContract]
    ) -> None:
        await append_outbox(repository, events)
        raise RuntimeError("outbox write failed")

    try:
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit_of_work:
            await unit_of_work.cash_balances.add(
                CashBalance(
                    balance_id="cash_atomic_fill",
                    exchange=fill.exchange,
                    account_id=fill.account_id,
                    currency="USD",
                    available=initial_cash,
                    reserved=Decimal(0),
                    total=initial_cash,
                    captured_at=fill.exchange_occurred_at - timedelta(seconds=1),
                )
            )
            await unit_of_work.commit()

        applied = await workflow.apply(fill, currency="USD", source_event_id=source)
        duplicate = await workflow.apply(fill, currency="USD", source_event_id=EventId("evt_retry"))
        assert applied.applied
        assert not duplicate.applied
        assert applied.journal_entry == duplicate.journal_entry

        with pytest.raises(DuplicateRecordError):
            await workflow.apply(second, currency="USD", source_event_id=source)
        with (
            patch.object(OutboxMessageRepository, "add_events", append_then_fail),
            pytest.raises(RuntimeError, match="outbox write failed"),
        ):
            await workflow.apply(second, currency="USD", source_event_id=outbox_failure)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit_of_work:
            assert (
                await unit_of_work.fills.get_by_exchange_key(
                    exchange=second.exchange,
                    account_id=second.account_id,
                    exchange_fill_id=second.exchange_fill_id,
                )
                is None
            )
            assert (
                await unit_of_work.positions.get_by_contract(
                    exchange=second.exchange,
                    account_id=second.account_id,
                    contract_id=second.contract_id,
                )
                is None
            )
            position = await unit_of_work.positions.get_by_contract(
                exchange=fill.exchange, account_id=fill.account_id, contract_id=fill.contract_id
            )
            assert isinstance(position, PositionV2)
            assert position.carrying_cost.amount == Decimal("0.90")
            assert position.quantity == 2
            assert position.aggregate_version == 1
            cash = await unit_of_work.cash_balances.get_record("cash_atomic_fill")
            assert cash is not None
            assert cash.balance.total == Decimal("9999999999999999999.090000000000000001")
            assert cash.aggregate_version == 1

        async with engine.connect() as connection:
            emitted = (
                await connection.execute(
                    text(
                        "SELECT e.event_type, e.schema_version, e.correlation_id, "
                        "e.payload = o.payload FROM pmrp_event.canonical_events e "
                        "JOIN pmrp_event.outbox_messages o ON e.event_id = o.event_id "
                        "WHERE e.causation_id = :source ORDER BY e.event_type"
                    ),
                    {"source": str(source)},
                )
            ).all()
            assert [(row[0], row[1], row[3]) for row in emitted] == [
                ("portfolio.cash_balance_changed", 1, True),
                ("portfolio.position_changed", 2, True),
            ]
            assert emitted[0][2] == emitted[1][2]
            rolled_back = (
                await connection.execute(
                    text(
                        "SELECT (SELECT count(*) FROM pmrp_event.canonical_events "
                        "WHERE causation_id = :source), "
                        "(SELECT count(*) FROM pmrp_event.outbox_messages "
                        "WHERE payload->'envelope'->>'causation_id' = :source)"
                    ),
                    {"source": str(outbox_failure)},
                )
            ).one()
            assert tuple(rolled_back) == (0, 0)
        assert (
            await workflow.apply(
                second, currency="USD", source_event_id=EventId("evt_atomic_fill_second")
            )
        ).applied
        increase = _repository_fill("atomic_increase")
        assert (
            await workflow.apply(
                increase, currency="USD", source_event_id=EventId("evt_atomic_fill_increase")
            )
        ).applied
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit_of_work:
            updated = await unit_of_work.positions.get_by_contract(
                exchange=fill.exchange, account_id=fill.account_id, contract_id=fill.contract_id
            )
            assert isinstance(updated, PositionV2)
            assert updated.quantity == 4
            assert updated.carrying_cost.amount == Decimal("1.80")
            assert updated.aggregate_version == 2

        batch_first = _repository_fill("atomic_batch_first")
        batch_second = _repository_fill("atomic_batch_second")
        first_source = EventId("evt_atomic_batch_first")
        second_source = EventId("evt_atomic_batch_second")

        async def post_batch(last_source: EventId) -> None:
            async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
                for item, event_id in ((batch_first, first_source), (batch_second, last_source)):
                    posted = await workflow.apply_in_transaction(
                        unit,
                        item,
                        currency="USD",
                        source_event_id=event_id,
                        require_cash_balance=True,
                    )
                    assert posted.applied
                await unit.commit()

        with pytest.raises(DuplicateRecordError):
            await post_batch(source)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.journal_entries.get_by_source_event(first_source) is None
            assert await unit.positions.get(updated.position_id) == updated
            for item in (batch_first, batch_second):
                assert (
                    await unit.fills.get_by_exchange_key(
                        exchange=item.exchange,
                        account_id=item.account_id,
                        exchange_fill_id=item.exchange_fill_id,
                    )
                    is None
                )
        await post_batch(second_source)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            batched = await unit.positions.get(updated.position_id)
            assert isinstance(batched, PositionV2)
            assert batched.quantity == 8
            assert batched.carrying_cost.amount == Decimal("3.60")
            assert batched.aggregate_version == 4
    finally:
        await engine.dispose()


async def _assert_audited_position_backfill() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    first = _repository_fill("legacy_backfill").model_copy(
        update={
            "account_id": AccountId("acct_legacy_backfill"),
            "quantity": Decimal(1),
            "price": Decimal(1),
        }
    )
    second = _repository_fill("legacy_backfill_second").model_copy(
        update={"account_id": first.account_id, "price": Decimal(0)}
    )
    first_source = EventId("evt_legacy_backfill_first")
    second_source = EventId("evt_legacy_backfill_second")
    source = EventId("evt_legacy_backfill_promotion")
    failure = EventId("evt_legacy_backfill_rollback")
    clock = FrozenClock(first.received_at + timedelta(minutes=2))
    factory = PortfolioEventFactory(
        EventFactory(
            clock=clock,
            registry=default_event_type_registry(),
            identifier_generator=DeterministicEventIdentifierGenerator(event_counter=300),
        )
    )
    available = {(first.fill_id, first_source): first}

    class ReplayEvidence:
        def get_original_fill(self, fill_id: FillId, *, source_event_id: EventId) -> Fill | None:
            return available.get((fill_id, source_event_id))

    workflow = PositionBackfillWorkflow(
        unit_of_work_factory=lambda: SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory),
        event_factory=factory,
        original_fills=ReplayEvidence(),
    )
    initial = apply_fill_to_position(None, first, currency="USD")
    increased = apply_fill_to_position(initial.position, second, currency="USD")
    before = increased.position
    historical_events = (
        factory.build_position_changed_event(
            current_position=initial.position,
            source_fill_id=first.fill_id,
            causation_id=first_source,
        ),
        factory.build_position_changed_event(
            current_position=before,
            previous_position=initial.position,
            source_fill_id=second.fill_id,
            causation_id=second_source,
        ),
    )
    journals = tuple(
        build_fill_journal_entry(
            fill=fill, projection=projection, source_event_id=lineage, created_at=clock.now()
        )
        for fill, projection, lineage in (
            (first, initial, first_source),
            (second, increased, second_source),
        )
    )
    legacy_ids = tuple(item.envelope.event_id for item in historical_events)
    append_outbox = OutboxMessageRepository.add_events

    async def append_then_fail(
        repository: OutboxMessageRepository, events: Iterable[CanonicalEventContract]
    ) -> None:
        await append_outbox(repository, events)
        raise RuntimeError("backfill audit publication failed")

    try:
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            await unit.positions.add(before)
            await unit.journal_entries.add_many(journals)
            await unit.canonical_events.add_events(historical_events)
            await unit.commit()
        with pytest.raises(PortfolioProjectionError, match="original unrounded fill evidence"):
            await workflow.apply(
                position_id=before.position_id, legacy_event_ids=legacy_ids, source_event_id=source
            )
        available[(second.fill_id, second_source)] = second
        with (
            patch.object(OutboxMessageRepository, "add_events", append_then_fail),
            pytest.raises(RuntimeError, match="backfill audit publication failed"),
        ):
            await workflow.apply(
                position_id=before.position_id, legacy_event_ids=legacy_ids, source_event_id=failure
            )
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            legacy = await unit.positions.get(before.position_id)
            assert isinstance(legacy, Position)
            assert legacy.aggregate_version == 2
            assert legacy.average_entry_price == Decimal("0.333333333333333333")
        result = await workflow.apply(
            position_id=before.position_id, legacy_event_ids=legacy_ids, source_event_id=source
        )
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            verified = await unit.positions.get(before.position_id)
            assert isinstance(verified, PositionV2)
            assert verified == result.backfill.position
            assert verified.carrying_cost == Money(amount="1", currency="USD")
            assert verified.aggregate_version == 3
            audit = await unit.canonical_events.get_position_change(result.publication_event_id)
            assert audit is not None
            assert audit.envelope.attributes["legacy_position_event_ids"] == legacy_ids
            assert (
                audit.envelope.attributes["basis_evidence_sha256"]
                == result.backfill.evidence_sha256
            )
            assert audit.previous_position is None
        async with engine.connect() as connection:
            counts = await connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM pmrp_event.canonical_events "
                    "WHERE causation_id = :failure), "
                    "(SELECT count(*) FROM pmrp_event.outbox_messages "
                    "WHERE payload->'envelope'->>'causation_id' = :failure), "
                    "(SELECT count(*) FROM pmrp_event.outbox_messages WHERE event_id = :audit_id)"
                ),
                {"failure": str(failure), "audit_id": str(result.publication_event_id)},
            )
            assert tuple(counts.one()) == (0, 0, 1)
    finally:
        await engine.dispose()


async def _assert_atomic_settlement_accounting_workflow() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    fill = _repository_fill("atomic_settlement").model_copy(
        update={"account_id": AccountId("acct_atomic_settlement")}
    )
    position = apply_fill_to_position_v2(None, fill, currency="USD").position
    settled_at = fill.received_at + timedelta(minutes=1)
    settlement = Settlement(
        settlement_id="set_atomic",
        market_id=fill.market_id,
        exchange=fill.exchange,
        status=SettlementStatus.SETTLED,
        winning_outcome_ids=(fill.outcome_id,),
        resolved_at=settled_at,
        finalized_at=settled_at,
        settled_at=settled_at,
        payout_per_unit=Decimal(1),
        source="exchange",
    )
    clock = FrozenClock(settled_at)
    workflow = SettlementAccountingWorkflow(
        unit_of_work_factory=lambda: SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory),
        event_factory=PortfolioEventFactory(
            EventFactory(
                clock=clock,
                registry=default_event_type_registry(),
                identifier_generator=DeterministicEventIdentifierGenerator(event_counter=100),
            )
        ),
        clock=clock,
    )
    key = {"position_id": position.position_id, "settlement_id": settlement.settlement_id}
    source = EventId("evt_atomic_settlement")
    failure = EventId("evt_atomic_settlement_failure")
    journal_id = derive_settlement_journal_entry_id(position, settlement)
    append_outbox = OutboxMessageRepository.add_events

    async def append_then_fail(
        repository: OutboxMessageRepository, events: Iterable[CanonicalEventContract]
    ) -> None:
        await append_outbox(repository, events)
        raise RuntimeError("settlement publication failed")

    try:
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            await unit.positions.add(position)
            with pytest.raises(InvariantViolationError, match="represented exactly"):
                await unit.settlements.add(
                    settlement.model_copy(update={"payout_per_unit": Decimal("5e-19")})
                )
            await unit.settlements.add(settlement)
            await unit.commit()
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            with pytest.raises(InvariantViolationError, match="immutable"):
                await unit.settlements.save(
                    settlement.model_copy(update={"payout_per_unit": Decimal("0.5")})
                )
            assert await unit.settlements.get(settlement.settlement_id) == settlement
        with pytest.raises(PortfolioProjectionError, match="requires an existing cash balance"):
            await workflow.apply(**key, currency="USD", source_event_id=source)

        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.positions.get(position.position_id) == position
            await unit.cash_balances.add(
                CashBalance(
                    balance_id="cash_atomic_settlement",
                    exchange=fill.exchange,
                    account_id=fill.account_id,
                    currency="USD",
                    available=Decimal(100),
                    reserved=Decimal(0),
                    total=Decimal(100),
                    captured_at=fill.exchange_occurred_at,
                )
            )
            await unit.commit()
        with (
            patch.object(OutboxMessageRepository, "add_events", append_then_fail),
            pytest.raises(RuntimeError, match="settlement publication failed"),
        ):
            await workflow.apply(**key, currency="USD", source_event_id=failure)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.positions.get(position.position_id) == position
            assert await unit.journal_entries.get(journal_id) is None
            cash = await unit.cash_balances.get_record("cash_atomic_settlement")
            assert cash is not None
            assert cash.balance.total == Decimal(100)
            assert cash.aggregate_version == 0

        applied, duplicate = sorted(
            await asyncio.gather(
                workflow.apply(**key, currency="USD", source_event_id=source),
                workflow.apply(**key, currency="USD", source_event_id=source),
            ),
            key=lambda result: result.applied,
            reverse=True,
        )
        assert applied.applied
        assert not duplicate.applied
        assert applied.journal_entry == duplicate.journal_entry
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            closed = await unit.positions.get(position.position_id)
            assert isinstance(closed, PositionV2)
            assert closed.aggregate_version == 2
            assert closed.quantity == closed.carrying_cost.amount == 0
            assert closed.realized_pnl.amount == Decimal("1.10")
            assert await unit.journal_entries.get(journal_id) == applied.journal_entry
            cash = await unit.cash_balances.get_record("cash_atomic_settlement")
            assert cash is not None
            assert cash.balance.total == Decimal(102)
            assert cash.aggregate_version == 1
        async with engine.connect() as connection:
            emitted = await connection.execute(
                text(
                    "SELECT e.event_type, e.correlation_id, e.payload = o.payload, e.event_id "
                    "FROM pmrp_event.canonical_events e "
                    "JOIN pmrp_event.outbox_messages o ON e.event_id = o.event_id "
                    "WHERE e.causation_id = :source ORDER BY e.event_type"
                ),
                {"source": str(source)},
            )
            rows = emitted.all()
            assert [(row[0], row[2]) for row in rows] == [
                ("portfolio.cash_balance_changed", True),
                ("portfolio.position_changed", True),
            ]
            assert rows[0][1] == rows[1][1]
            rolled_back = await connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM pmrp_event.canonical_events "
                    "WHERE causation_id = :failure), "
                    "(SELECT count(*) FROM pmrp_event.outbox_messages "
                    "WHERE payload->'envelope'->>'causation_id' = :failure)"
                ),
                {"failure": str(failure)},
            )
            assert tuple(rolled_back.one()) == (0, 0)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.canonical_events.get_position_change(rows[0][3]) is None
            original_event = await unit.canonical_events.get_position_change(rows[1][3])
            assert original_event is not None
            assert original_event.envelope.schema_version == 2
            assert original_event.previous_position == position
            assert original_event.current_position == closed
        correction_time = settled_at + timedelta(seconds=1)
        first_correction = Settlement(
            settlement_id="set_atomic_correction",
            market_id=settlement.market_id,
            exchange=settlement.exchange,
            status=SettlementStatus.CORRECTED,
            winning_outcome_ids=("out_no",),
            resolved_at=settled_at,
            finalized_at=settled_at,
            settled_at=correction_time,
            payout_per_unit=Decimal(1),
            source="exchange",
            correction_of_settlement_id=settlement.settlement_id,
        )
        second_correction = Settlement.model_validate(
            {
                **first_correction.model_dump(),
                "settlement_id": "set_atomic_second_correction",
                "winning_outcome_ids": (fill.outcome_id,),
                "payout_per_unit": Decimal("0.50"),
                "settled_at": correction_time + timedelta(seconds=1),
                "correction_of_settlement_id": first_correction.settlement_id,
            }
        )
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            await unit.settlements.add(first_correction)
            await unit.settlements.add(second_correction)
            await unit.commit()
        correction_clock = FrozenClock(correction_time + timedelta(seconds=2))
        correction_workflow = SettlementCorrectionWorkflow(
            unit_of_work_factory=lambda: SqlAlchemyPortfolioUnitOfWork(
                session_factory=session_factory
            ),
            event_factory=PortfolioEventFactory(
                EventFactory(
                    clock=correction_clock,
                    registry=default_event_type_registry(),
                    identifier_generator=DeterministicEventIdentifierGenerator(event_counter=200),
                )
            ),
            clock=correction_clock,
        )

        async def apply_correction(
            target: Settlement, source_id: EventId
        ) -> SettlementPostingResult:
            return await correction_workflow.apply(
                position_id=position.position_id,
                original_settlement_id=settlement.settlement_id,
                original_position_event_id=original_event.envelope.event_id,
                corrected_settlement_id=target.settlement_id,
                source_event_id=source_id,
            )

        correction_failed = EventId("evt_atomic_settlement_correction_failed")
        with (
            patch.object(OutboxMessageRepository, "add_events", append_then_fail),
            pytest.raises(RuntimeError, match="settlement publication failed"),
        ):
            await apply_correction(first_correction, correction_failed)
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            assert await unit.positions.get(position.position_id) == closed
            assert await unit.journal_entries.get_by_source_event(correction_failed) is None
            cash = await unit.cash_balances.get_record("cash_atomic_settlement")
            assert cash is not None
            assert cash.balance.total == Decimal(102)

        first_posted = await apply_correction(
            first_correction, EventId("evt_atomic_correction_first")
        )
        last_source = EventId("evt_atomic_correction_second")
        last_posted = await apply_correction(second_correction, last_source)
        duplicate_first = await apply_correction(
            first_correction, EventId("evt_atomic_correction_retry")
        )
        assert first_posted.applied
        assert last_posted.applied
        assert not duplicate_first.applied
        assert duplicate_first.journal_entry == first_posted.journal_entry
        assert all(
            line.amount == 0
            for posting in (first_posted, last_posted)
            for line in posting.journal_entry.lines
            if line.account_code == ACCOUNT_POSITION_COST
        )
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            corrected_position = await unit.positions.get(position.position_id)
            assert isinstance(corrected_position, PositionV2)
            assert corrected_position.aggregate_version == 4
            assert corrected_position.carrying_cost.amount == 0
            assert corrected_position.realized_pnl.amount == Decimal("0.10")
            assert await unit.journal_entries.get(journal_id) == applied.journal_entry
            cash = await unit.cash_balances.get_record("cash_atomic_settlement")
            assert cash is not None
            assert cash.balance.total == Decimal(101)
            assert cash.aggregate_version == 3
        async with engine.connect() as connection:
            correction_rollback = await connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM pmrp_event.canonical_events "
                    "WHERE causation_id = :failure), "
                    "(SELECT count(*) FROM pmrp_event.outbox_messages "
                    "WHERE payload->'envelope'->>'causation_id' = :failure)"
                ),
                {"failure": str(correction_failed)},
            )
            assert tuple(correction_rollback.one()) == (0, 0)
            evidence_row = await connection.execute(
                text(
                    "SELECT e.payload->'envelope'->'attributes', e.payload = o.payload "
                    "FROM pmrp_event.canonical_events e "
                    "JOIN pmrp_event.outbox_messages o ON e.event_id = o.event_id "
                    "WHERE e.causation_id = :source AND e.event_type = 'portfolio.position_changed'"
                ),
                {"source": str(last_source)},
            )
            attributes, outbox_matches = evidence_row.one()
            assert outbox_matches
            assert attributes == {
                "original_position_event_id": str(original_event.envelope.event_id),
                "original_position_schema_version": 2,
                "original_settlement_journal_id": journal_id,
                "previous_settlement_journal_id": first_posted.journal_entry.journal_entry_id,
            }
    finally:
        await engine.dispose()


async def _assert_position_carrying_cost_migration() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    existing = "pos_01j00000000000000000000001"
    try:
        async with engine.begin() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT quantity, average_entry_price, carrying_cost_amount "
                        "FROM pmrp_portfolio.positions WHERE position_id = :position_id"
                    ),
                    {"position_id": existing},
                )
            ).one()
            assert tuple(row) == (Decimal("5"), Decimal("0.42"), None)
            updated = await connection.execute(
                text(
                    "UPDATE pmrp_portfolio.positions SET carrying_cost_amount = 2.10 "
                    "WHERE position_id = :position_id RETURNING carrying_cost_amount"
                ),
                {"position_id": existing},
            )
            assert updated.scalar_one() == Decimal("2.10")
        async with create_session_factory(engine)() as session:
            repository = PositionRepository(session)
            position = await repository.get(existing)
            assert isinstance(position, PositionV2)
            assert position.carrying_cost.amount == Decimal("2.10")
            position_fields = position.model_dump(exclude={"carrying_cost"})
            position_fields["aggregate_version"] = position.aggregate_version + 1
            legacy = Position.model_validate(position_fields)
            with pytest.raises(ConcurrencyConflictError):
                await repository.save(legacy, expected_version=position.aggregate_version)
            updated_position = PositionV2.model_validate(
                {**position_fields, "carrying_cost": position.carrying_cost}
            )
            await repository.save(updated_position, expected_version=position.aggregate_version)
            assert await repository.get(existing) == updated_position
    finally:
        await engine.dispose()

    await _assert_integrity_error(
        "UPDATE pmrp_portfolio.positions SET carrying_cost_amount = -1 "
        "WHERE position_id = 'pos_01j00000000000000000000001'"
    )
    await _assert_integrity_error(
        "UPDATE pmrp_portfolio.positions SET carrying_cost_amount = 'NaN'::numeric "
        "WHERE position_id = 'pos_01j00000000000000000000001'"
    )
    await _assert_integrity_error(
        "UPDATE pmrp_portfolio.positions SET quantity = 0, average_entry_price = NULL "
        "WHERE position_id = 'pos_01j00000000000000000000001'"
    )


async def _assert_portfolio_storage_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_portfolio.positions (
            position_id,
            exchange,
            account_id,
            market_id,
            contract_id,
            outcome_id,
            quantity,
            currency,
            last_updated_at
        )
        VALUES (
            'pos_01j00000000000000000000002',
            'kalshi',
            'acct_01j00000000000000000000001',
            'mkt_01j00000000000000000000001',
            'ctr_01j00000000000000000000001',
            'out_01j00000000000000000000001',
            1.000000000000000000,
            'USD',
            '2026-07-29T12:14:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_portfolio.cash_balances (
            balance_id,
            exchange,
            account_id,
            currency,
            available,
            reserved,
            total,
            captured_at
        )
        VALUES (
            'bal_01j00000000000000000000002',
            'kalshi',
            'acct_01j00000000000000000000002',
            'USD',
            5.000000000000000000,
            2.000000000000000000,
            10.000000000000000000,
            '2026-07-29T12:14:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_portfolio.journal_entries (
            journal_entry_id,
            occurred_at,
            source_event_id,
            reference_type,
            reference_id,
            description
        )
        VALUES (
            'journal_01j00000000000000000000002',
            '2026-07-29T12:14:00Z',
            'evt_01j00000000000000000000008',
            'fill',
            'fill_01j00000000000000000000001',
            'Duplicate event journal'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_portfolio.journal_lines (
            journal_entry_id,
            line_number,
            account_code,
            amount,
            currency
        )
        VALUES (
            'journal_missing',
            1,
            'cash',
            1.000000000000000000,
            'USD'
        )
        """
    )


async def _pnl_settlements_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            pnl_attribution_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_portfolio",
                table_name="pnl_attributions",
            )
            pnl_attribution_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_portfolio.pnl_attributions",
            )
            pnl_attribution_index_names = await _index_names(
                connection,
                schema_name="pmrp_portfolio",
                table_name="pnl_attributions",
                expected_names=("ix_pnl_attributions__strategy_period",),
            )
            settlement_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_portfolio",
                table_name="settlements",
            )
            settlement_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_portfolio.settlements",
            )
            settlement_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_portfolio.settlements",
                constraint_type="f",
            )
            settlement_index_names = await _index_names(
                connection,
                schema_name="pmrp_portfolio",
                table_name="settlements",
                expected_names=("ix_settlements__market_created",),
            )
            settlement_market_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%created_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_portfolio'
                              AND tablename = 'settlements'
                              AND indexname = 'ix_settlements__market_created'
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.pnl_attributions (
                        attribution_id,
                        strategy_id,
                        market_id,
                        exchange,
                        starts_at,
                        ends_at,
                        currency,
                        realized_trading_pnl,
                        unrealized_pnl_change,
                        fees,
                        rebates,
                        slippage,
                        settlement_pnl,
                        total_pnl,
                        calculation_version
                    )
                    VALUES (
                        'pnl_01j00000000000000000000001',
                        'strat_fed_value_v1',
                        'mkt_01j00000000000000000000001',
                        'kalshi',
                        '2026-07-29T00:00:00Z',
                        '2026-07-30T00:00:00Z',
                        'USD',
                        1.250000000000000000,
                        0.100000000000000000,
                        0.010000000000000000,
                        0.005000000000000000,
                        0.020000000000000000,
                        0.500000000000000000,
                        1.825000000000000000,
                        'weighted-average-v1'
                    )
                    """
                )
            )
            inserted_pnl_attribution = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            realized_trading_pnl,
                            unrealized_pnl_change,
                            fees,
                            rebates,
                            slippage,
                            settlement_pnl,
                            total_pnl,
                            created_at IS NOT NULL
                        FROM pmrp_portfolio.pnl_attributions
                        WHERE attribution_id = 'pnl_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.settlements (
                        settlement_id,
                        market_id,
                        exchange,
                        status,
                        source
                    )
                    VALUES (
                        'settle_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'kalshi',
                        'pending',
                        'exchange'
                    )
                    """
                )
            )
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_portfolio.settlements (
                        settlement_id,
                        market_id,
                        exchange,
                        status,
                        winning_outcome_ids,
                        resolved_at,
                        finalized_at,
                        settled_at,
                        payout_per_unit,
                        source,
                        source_reference,
                        correction_of_settlement_id
                    )
                    VALUES (
                        'settle_01j00000000000000000000002',
                        'mkt_01j00000000000000000000001',
                        'kalshi',
                        'finalized',
                        ARRAY['out_01j00000000000000000000001']::text[],
                        '2026-07-29T12:15:00Z',
                        '2026-07-29T12:16:00Z',
                        '2026-07-29T12:17:00Z',
                        1.000000000000000000,
                        'operator',
                        'manual-correction-1',
                        'settle_01j00000000000000000000001'
                    )
                    """
                )
            )
            inserted_settlement = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            winning_outcome_ids,
                            created_at IS NOT NULL,
                            payout_per_unit
                        FROM pmrp_portfolio.settlements
                        WHERE settlement_id = 'settle_01j00000000000000000000002'
                        """
                    )
                )
            ).one()
            return (
                pnl_attribution_table_exists,
                pnl_attribution_primary_key_columns,
                pnl_attribution_index_names,
                _numeric_18_text(inserted_pnl_attribution[0]),
                _numeric_18_text(inserted_pnl_attribution[1]),
                _numeric_18_text(inserted_pnl_attribution[2]),
                _numeric_18_text(inserted_pnl_attribution[3]),
                _numeric_18_text(inserted_pnl_attribution[4]),
                _numeric_18_text(inserted_pnl_attribution[5]),
                _numeric_18_text(inserted_pnl_attribution[6]),
                bool(inserted_pnl_attribution[7]),
                settlement_table_exists,
                settlement_primary_key_columns,
                settlement_foreign_key_names,
                settlement_index_names,
                settlement_market_index_descending,
                tuple(str(outcome_id) for outcome_id in inserted_settlement[0]),
                bool(inserted_settlement[1]),
                _numeric_18_text(inserted_settlement[2]),
            )
    finally:
        await engine.dispose()


async def _assert_exact_pnl_attribution_round_trip() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    start = datetime(2026, 7, 29, 12, tzinfo=UTC)
    attribution = PnlAttribution(
        attribution_id="pnl_exact_ledger_scale",
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        realized_trading_pnl=Money(
            amount="10000000000000000000.000000000000000001", currency="USD"
        ),
        unrealized_pnl_change=Money(amount="-10000000000000000000", currency="USD"),
        fees=Money(amount="0", currency="USD"),
        rebates=Money(amount="0", currency="USD"),
        total_pnl=Money(amount="1e-18", currency="USD"),
        calculation_version=EXACT_JOURNAL_PNL_ATTRIBUTION_VERSION,
    )
    try:
        async with session_factory() as session:
            await PnlAttributionRepository(session).add(attribution)
            await session.commit()
        async with session_factory() as session:
            repository = PnlAttributionRepository(session)
            assert await repository.get(attribution.attribution_id) == attribution
            legacy = attribution.model_copy(
                update={"calculation_version": "journal_pnl_attribution_v1"}
            )
            with pytest.raises(ConcurrencyConflictError, match="PnL attribution update conflict"):
                await repository.save(legacy)
            assert await repository.get(attribution.attribution_id) == attribution
    finally:
        await engine.dispose()


async def _assert_pnl_settlements_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_portfolio.settlements (
            settlement_id,
            market_id,
            exchange,
            status,
            source,
            correction_of_settlement_id
        )
        VALUES (
            'settle_01j00000000000000000000003',
            'mkt_01j00000000000000000000001',
            'kalshi',
            'corrected',
            'operator',
            'settle_missing'
        )
        """
    )


async def _risk_storage_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    int,
    str,
    bool,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
    str,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    str,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            risk_limit_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_limits",
            )
            risk_limit_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_risk.risk_limits",
            )
            risk_limit_index_names = await _index_names(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_limits",
                expected_names=("ix_risk_limits__active_scope",),
            )
            risk_limit_active_index_partial = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%WHERE (enabled = true)%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'risk_limits'
                              AND indexname = 'ix_risk_limits__active_scope'
                            """
                        )
                    )
                ).scalar_one()
            )
            risk_decision_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_decisions",
            )
            risk_decision_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_risk.risk_decisions",
            )
            risk_decision_partitioned = await _partitioned_table_exists(
                connection,
                "pmrp_risk.risk_decisions",
            )
            risk_decision_index_names = await _index_names(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_decisions",
                expected_names=(
                    "ix_risk_decisions__intent",
                    "ix_risk_decisions__status_time",
                ),
            )
            risk_decision_status_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%evaluated_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'risk_decisions'
                              AND indexname = 'ix_risk_decisions__status_time'
                            """
                        )
                    )
                ).scalar_one()
            )
            risk_breach_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_breaches",
            )
            risk_breach_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_risk.risk_breaches",
            )
            risk_breach_index_names = await _index_names(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_breaches",
                expected_names=("ix_risk_breaches__open_severity",),
            )
            risk_breach_open_index_partial = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%WHERE (resolved_at IS NULL)%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'risk_breaches'
                              AND indexname = 'ix_risk_breaches__open_severity'
                            """
                        )
                    )
                ).scalar_one()
            )
            risk_breach_open_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%detected_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'risk_breaches'
                              AND indexname = 'ix_risk_breaches__open_severity'
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_risk.risk_limits (
                        risk_limit_id,
                        rule_id,
                        rule_version,
                        scope,
                        scope_id,
                        limit_type,
                        limit_value,
                        unit,
                        effective_at,
                        enabled,
                        created_by
                    )
                    VALUES (
                        'risk_limit_01j00000000000000000000001',
                        'max_position',
                        'v1',
                        'account',
                        'acct_01j00000000000000000000001',
                        'quantity',
                        100.000000000000000000,
                        'contracts',
                        '2026-07-29T12:18:00Z',
                        true,
                        'operator'
                    )
                    """
                )
            )
            inserted_risk_limit = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            created_at IS NOT NULL,
                            aggregate_version,
                            limit_value
                        FROM pmrp_risk.risk_limits
                        WHERE risk_limit_id = 'risk_limit_01j00000000000000000000001'
                        """
                    )
                )
            ).one()

            await _create_risk_decision_test_partition(connection)
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_risk.risk_decisions (
                        evaluated_at,
                        risk_decision_id,
                        intent_id,
                        status,
                        input_snapshot_id,
                        approved_quantity,
                        approved_limit_price,
                        approval_expires_at,
                        configuration_hash,
                        correlation_id,
                        rule_results,
                        payload_hash
                    )
                    VALUES (
                        '2026-07-29T12:18:00Z',
                        'rdec_01j00000000000000000000001',
                        'intent_01j00000000000000000000001',
                        'approved',
                        'risk_input_01j00000000000000000000001',
                        10.000000000000000000,
                        0.420000000000000000,
                        '2026-07-29T12:19:00Z',
                        'sha256:risk-config',
                        'corr_01j00000000000000000000001',
                        '[{"rule_id": "max_position", "passed": true}]'::jsonb,
                        'sha256:risk-decision'
                    )
                    """
                )
            )
            inserted_risk_decision = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            approved_quantity,
                            approved_limit_price,
                            rule_results @> '[{"rule_id": "max_position", "passed": true}]'::jsonb
                        FROM pmrp_risk.risk_decisions
                        WHERE risk_decision_id = 'rdec_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_risk.risk_breaches (
                        breach_id,
                        rule_id,
                        rule_version,
                        scope,
                        scope_id,
                        severity,
                        detected_at,
                        observed_value,
                        limit_value,
                        unit,
                        action_taken,
                        correlation_id
                    )
                    VALUES (
                        'breach_01j00000000000000000000001',
                        'max_position',
                        'v1',
                        'account',
                        'acct_01j00000000000000000000001',
                        'high',
                        '2026-07-29T12:18:30Z',
                        125.000000000000000000,
                        100.000000000000000000,
                        'contracts',
                        'blocked',
                        'corr_01j00000000000000000000001'
                    )
                    """
                )
            )
            inserted_risk_breach = (
                await connection.execute(
                    text(
                        """
                        SELECT observed_value, limit_value
                        FROM pmrp_risk.risk_breaches
                        WHERE breach_id = 'breach_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                risk_limit_table_exists,
                risk_limit_primary_key_columns,
                risk_limit_index_names,
                risk_limit_active_index_partial,
                bool(inserted_risk_limit[0]),
                int(inserted_risk_limit[1]),
                _numeric_18_text(inserted_risk_limit[2]),
                risk_decision_table_exists,
                risk_decision_primary_key_columns,
                risk_decision_partitioned,
                risk_decision_index_names,
                risk_decision_status_index_descending,
                _numeric_18_text(inserted_risk_decision[0]),
                _numeric_18_text(inserted_risk_decision[1]),
                bool(inserted_risk_decision[2]),
                risk_breach_table_exists,
                risk_breach_primary_key_columns,
                risk_breach_index_names,
                risk_breach_open_index_partial,
                risk_breach_open_index_descending,
                _numeric_18_text(inserted_risk_breach[0]),
                _numeric_18_text(inserted_risk_breach[1]),
            )
    finally:
        await engine.dispose()


async def _assert_risk_storage_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_risk.risk_limits (
            risk_limit_id,
            rule_id,
            rule_version,
            scope,
            limit_type,
            unit,
            effective_at,
            enabled,
            created_by
        )
        VALUES (
            'risk_limit_01j00000000000000000000002',
            'max_position',
            'v1',
            'account',
            'quantity',
            'contracts',
            '2026-07-29T12:18:00Z',
            true,
            'operator'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_risk.risk_decisions (
            evaluated_at,
            risk_decision_id,
            intent_id,
            status,
            input_snapshot_id,
            configuration_hash,
            correlation_id,
            rule_results,
            payload_hash
        )
        VALUES (
            '2026-07-29T12:18:00Z',
            'rdec_01j00000000000000000000001',
            'intent_01j00000000000000000000001',
            'rejected',
            'risk_input_01j00000000000000000000002',
            'sha256:risk-config',
            'corr_01j00000000000000000000001',
            '[{"rule_id": "max_position", "passed": false}]'::jsonb,
            'sha256:risk-decision-duplicate'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_risk.risk_breaches (
            breach_id,
            rule_id,
            rule_version,
            scope,
            severity,
            detected_at,
            correlation_id
        )
        VALUES (
            'breach_01j00000000000000000000002',
            'max_position',
            'v1',
            'account',
            'high',
            '2026-07-29T12:18:30Z',
            'corr_01j00000000000000000000001'
        )
        """
    )


async def _risk_input_snapshot_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    int,
    bool,
    bool,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            risk_input_snapshot_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_input_snapshots",
            )
            risk_input_snapshot_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_risk.risk_input_snapshots",
            )
            risk_input_snapshot_check_names = await _check_constraint_names(
                connection,
                "pmrp_risk.risk_input_snapshots",
            )
            risk_input_snapshot_index_names = await _index_names(
                connection,
                schema_name="pmrp_risk",
                table_name="risk_input_snapshots",
                expected_names=(
                    "ix_risk_input_snapshots__account_market_time",
                    "ix_risk_input_snapshots__payload_hash",
                    "ix_risk_input_snapshots__strategy_time",
                ),
            )
            strategy_time_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%captured_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'risk_input_snapshots'
                              AND indexname = 'ix_risk_input_snapshots__strategy_time'
                            """
                        )
                    )
                ).scalar_one()
            )
            account_market_time_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%captured_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'risk_input_snapshots'
                              AND indexname = 'ix_risk_input_snapshots__account_market_time'
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_risk.risk_input_snapshots (
                        risk_input_snapshot_id,
                        captured_at,
                        strategy_id,
                        exchange,
                        account_id,
                        market_id,
                        current_position,
                        open_order_quantity,
                        available_balance,
                        gross_exposure,
                        net_exposure,
                        daily_realized_pnl,
                        daily_unrealized_pnl,
                        market_data_age_ms,
                        reconciliation_healthy,
                        kill_switch_clear,
                        payload_hash
                    )
                    VALUES (
                        'risk_input_01j00000000000000000000001',
                        '2026-07-29T12:17:59Z',
                        'strat_01j00000000000000000000001',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        12.500000000000000000,
                        2.000000000000000000,
                        1000.000000000000000000,
                        50.000000000000000000,
                        -5.000000000000000000,
                        1.250000000000000000,
                        -0.500000000000000000,
                        1500,
                        true,
                        true,
                        'sha256:risk-input-snapshot'
                    )
                    """
                )
            )
            inserted_snapshot = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            current_position,
                            open_order_quantity,
                            available_balance,
                            gross_exposure,
                            net_exposure,
                            daily_realized_pnl,
                            daily_unrealized_pnl,
                            market_data_age_ms,
                            reconciliation_healthy,
                            kill_switch_clear,
                            payload_hash
                        FROM pmrp_risk.risk_input_snapshots
                        WHERE risk_input_snapshot_id = 'risk_input_01j00000000000000000000001'
                        """
                    )
                )
            ).one()

            return (
                risk_input_snapshot_table_exists,
                risk_input_snapshot_primary_key_columns,
                risk_input_snapshot_check_names,
                risk_input_snapshot_index_names,
                strategy_time_index_descending,
                account_market_time_index_descending,
                _numeric_18_text(inserted_snapshot[0]),
                _numeric_18_text(inserted_snapshot[1]),
                _numeric_18_text(inserted_snapshot[2]),
                _numeric_18_text(inserted_snapshot[3]),
                _numeric_18_text(inserted_snapshot[4]),
                _numeric_18_text(inserted_snapshot[5]),
                _numeric_18_text(inserted_snapshot[6]),
                int(inserted_snapshot[7]),
                bool(inserted_snapshot[8]),
                bool(inserted_snapshot[9]),
                str(inserted_snapshot[10]),
            )
    finally:
        await engine.dispose()


async def _assert_risk_input_snapshot_constraints() -> None:
    statement = """
        INSERT INTO pmrp_risk.risk_input_snapshots (
            risk_input_snapshot_id,
            captured_at,
            strategy_id,
            exchange,
            account_id,
            market_id,
            current_position,
            open_order_quantity,
            available_balance,
            gross_exposure,
            net_exposure,
            daily_realized_pnl,
            daily_unrealized_pnl,
            market_data_age_ms,
            reconciliation_healthy,
            kill_switch_clear,
            payload_hash
        )
        VALUES (
            :snapshot_id,
            '2026-07-29T12:17:59Z',
            'strat_01j00000000000000000000001',
            'kalshi',
            'acct_01j00000000000000000000001',
            'mkt_01j00000000000000000000001',
            12.500000000000000000,
            :open_order_quantity,
            :available_balance,
            :gross_exposure,
            -5.000000000000000000,
            1.250000000000000000,
            -0.500000000000000000,
            :market_data_age_ms,
            true,
            true,
            :payload_hash
        )
        """
    invalid_rows = (
        (
            "risk_input_bad_open_order",
            Decimal("-1.000000000000000000"),
            Decimal("1000.000000000000000000"),
            Decimal("50.000000000000000000"),
            1500,
        ),
        (
            "risk_input_bad_balance",
            Decimal("2.000000000000000000"),
            Decimal("-1.000000000000000000"),
            Decimal("50.000000000000000000"),
            1500,
        ),
        (
            "risk_input_bad_gross",
            Decimal("2.000000000000000000"),
            Decimal("1000.000000000000000000"),
            Decimal("-1.000000000000000000"),
            1500,
        ),
        (
            "risk_input_bad_market_age",
            Decimal("2.000000000000000000"),
            Decimal("1000.000000000000000000"),
            Decimal("50.000000000000000000"),
            -1,
        ),
    )
    for (
        snapshot_id,
        open_order_quantity,
        available_balance,
        gross_exposure,
        market_data_age_ms,
    ) in invalid_rows:
        await _assert_integrity_error(
            statement,
            {
                "snapshot_id": snapshot_id,
                "open_order_quantity": open_order_quantity,
                "available_balance": available_balance,
                "gross_exposure": gross_exposure,
                "market_data_age_ms": market_data_age_ms,
                "payload_hash": f"sha256:{snapshot_id}",
            },
        )


async def _assert_paper_kill_switch_activation_is_ordered() -> None:
    engine = create_database_engine(database_config_from_environment(os.environ, fallback_url=None))
    sessions = create_session_factory(engine)
    now = datetime(2026, 7, 29, 13, tzinfo=UTC)
    account = AccountId("acct_atomic_paper_control")
    exchange = ExchangeId("xchg_kalshi")
    market = MarketId("mkt_atomic_paper_control")
    strategy = StrategyId("strat_atomic_paper_control")
    switch = KillSwitchState(
        kill_switch_id="kill_atomic_paper_control",
        scope=KillSwitchScope.STRATEGY,
        scope_id=str(strategy),
        active=True,
        activated_at=now,
        activated_by="test_operator",
        activation_reason="paper control test",
        version=0,
    )
    reader_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def evaluate_after_activation() -> bool:
        async with sessions() as session:
            await session.execute(text("SET LOCAL lock_timeout = '10s'"))
            await session.execute(text("SET LOCAL statement_timeout = '15s'"))
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            reader_pid.set_result(pid)
            return await KillSwitchRepository(session).lock_paper_execution_clear(
                account_id=account, exchange_id=exchange, market_id=market, strategy_id=strategy
            )

    try:
        async with sessions() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            with pytest.raises(InvariantViolationError, match="requires READ COMMITTED"):
                await KillSwitchRepository(session).lock_paper_execution_clear(
                    account_id=account, exchange_id=exchange, market_id=market, strategy_id=strategy
                )

        async with asyncio.TaskGroup() as tasks, sessions() as writer:
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(writer_pid, int)
            await KillSwitchRepository(writer).add(switch)
            evaluation = tasks.create_task(evaluate_after_activation())
            pid = await asyncio.wait_for(reader_pid, timeout=5)
            async with engine.connect() as observer, asyncio.timeout(5):
                for _ in range(500):
                    blocked = await observer.scalar(
                        text(
                            "SELECT CAST(:writer AS integer) = "
                            "ANY(pg_blocking_pids(CAST(:reader AS integer)))"
                        ),
                        {"writer": writer_pid, "reader": pid},
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("paper authorization did not wait for kill-switch activation")
            await writer.commit()
        assert not evaluation.result()

        async with sessions() as session:
            assert await KillSwitchRepository(session).lock_paper_execution_clear(
                account_id=account,
                exchange_id=exchange,
                market_id=market,
                strategy_id=StrategyId("strat_unrelated_paper_control"),
            )

        async with sessions.begin() as session:
            assert (
                await KillSwitchRepository(session).release(
                    switch.kill_switch_id,
                    released_at=now + timedelta(seconds=1),
                    released_by="test_operator",
                    release_reason="finish paper control test",
                )
                == 1
            )

        async with sessions() as session:
            assert await KillSwitchRepository(session).lock_paper_execution_clear(
                account_id=account, exchange_id=exchange, market_id=market, strategy_id=strategy
            )
    finally:
        await engine.dispose()


async def _kill_switch_reservations_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    bool,
    int,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    str,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            kill_switch_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_risk",
                table_name="kill_switches",
            )
            kill_switch_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_risk.kill_switches",
            )
            kill_switch_index_names = await _index_names(
                connection,
                schema_name="pmrp_risk",
                table_name="kill_switches",
                expected_names=("uq_kill_switches__active_scope",),
            )
            kill_switch_active_index_partial = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%WHERE (active = true)%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'kill_switches'
                              AND indexname = 'uq_kill_switches__active_scope'
                            """
                        )
                    )
                ).scalar_one()
            )
            kill_switch_active_index_functional = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%COALESCE(scope_id,%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'kill_switches'
                              AND indexname = 'uq_kill_switches__active_scope'
                            """
                        )
                    )
                ).scalar_one()
            )
            reservation_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_risk",
                table_name="capital_reservations",
            )
            reservation_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_risk.capital_reservations",
            )
            reservation_unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_risk.capital_reservations",
                constraint_type="u",
            )
            reservation_index_names = await _index_names(
                connection,
                schema_name="pmrp_risk",
                table_name="capital_reservations",
                expected_names=("ix_capital_reservations__active_expiry",),
            )
            reservation_active_expiry_index_partial = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%WHERE (released_at IS NULL)%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_risk'
                              AND tablename = 'capital_reservations'
                              AND indexname = 'ix_capital_reservations__active_expiry'
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_risk.kill_switches (
                        kill_switch_id,
                        scope,
                        active,
                        activated_at,
                        activated_by,
                        activation_reason
                    )
                    VALUES (
                        'kill_01j00000000000000000000001',
                        'global',
                        true,
                        '2026-07-29T12:20:00Z',
                        'operator',
                        'risk incident'
                    )
                    """
                )
            )
            inserted_kill_switch = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            created_at IS NOT NULL,
                            updated_at IS NOT NULL,
                            aggregate_version
                        FROM pmrp_risk.kill_switches
                        WHERE kill_switch_id = 'kill_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_risk.capital_reservations (
                        reservation_id,
                        intent_id,
                        strategy_id,
                        exchange,
                        account_id,
                        market_id,
                        quantity,
                        notional,
                        currency,
                        status,
                        created_at,
                        expires_at
                    )
                    VALUES (
                        'reserve_01j00000000000000000000001',
                        'intent_01j00000000000000000000001',
                        'strat_fed_value_v1',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        10.000000000000000000,
                        4.200000000000000000,
                        'USD',
                        'active',
                        '2026-07-29T12:20:00Z',
                        '2026-07-29T12:25:00Z'
                    )
                    """
                )
            )
            inserted_reservation = (
                await connection.execute(
                    text(
                        """
                        SELECT quantity, notional
                        FROM pmrp_risk.capital_reservations
                        WHERE reservation_id = 'reserve_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                kill_switch_table_exists,
                kill_switch_primary_key_columns,
                kill_switch_index_names,
                kill_switch_active_index_partial,
                kill_switch_active_index_functional,
                bool(inserted_kill_switch[0]),
                int(inserted_kill_switch[2]),
                bool(inserted_kill_switch[1]),
                reservation_table_exists,
                reservation_primary_key_columns,
                reservation_unique_constraint_names,
                reservation_index_names,
                reservation_active_expiry_index_partial,
                _numeric_18_text(inserted_reservation[0]),
                _numeric_18_text(inserted_reservation[1]),
            )
    finally:
        await engine.dispose()


async def _assert_kill_switch_reservations_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_risk.kill_switches (
            kill_switch_id,
            scope,
            active
        )
        VALUES (
            'kill_01j00000000000000000000002',
            'global',
            true
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_risk.capital_reservations (
            reservation_id,
            intent_id,
            strategy_id,
            exchange,
            account_id,
            market_id,
            quantity,
            notional,
            currency,
            status,
            created_at,
            expires_at
        )
        VALUES (
            'reserve_01j00000000000000000000002',
            'intent_01j00000000000000000000001',
            'strat_fed_value_v1',
            'kalshi',
            'acct_01j00000000000000000000001',
            'mkt_01j00000000000000000000001',
            1.000000000000000000,
            0.420000000000000000,
            'USD',
            'active',
            '2026-07-29T12:21:00Z',
            '2026-07-29T12:26:00Z'
        )
        """
    )


async def _reconciliation_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    int,
    int,
    int,
    int,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            run_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_ops",
                table_name="reconciliation_runs",
            )
            run_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_ops.reconciliation_runs",
            )
            run_index_names = await _index_names(
                connection,
                schema_name="pmrp_ops",
                table_name="reconciliation_runs",
                expected_names=("ix_reconciliation_runs__account_time",),
            )
            run_account_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%started_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_ops'
                              AND tablename = 'reconciliation_runs'
                              AND indexname = 'ix_reconciliation_runs__account_time'
                            """
                        )
                    )
                ).scalar_one()
            )
            mismatch_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_ops",
                table_name="reconciliation_mismatches",
            )
            mismatch_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_ops.reconciliation_mismatches",
            )
            mismatch_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_ops.reconciliation_mismatches",
                constraint_type="f",
            )
            mismatch_index_names = await _index_names(
                connection,
                schema_name="pmrp_ops",
                table_name="reconciliation_mismatches",
                expected_names=("ix_reconciliation_mismatches__run",),
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_ops.reconciliation_runs (
                        reconciliation_id,
                        exchange,
                        account_id,
                        started_at,
                        status,
                        initiated_by,
                        reason
                    )
                    VALUES (
                        'recon_01j00000000000000000000001',
                        'kalshi',
                        'acct_01j00000000000000000000001',
                        '2026-07-29T12:30:00Z',
                        'mismatch',
                        'system',
                        'scheduled check'
                    )
                    """
                )
            )
            inserted_run = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            created_at IS NOT NULL,
                            open_orders_checked,
                            positions_checked,
                            balances_checked,
                            fills_checked,
                            trading_gate_released
                        FROM pmrp_ops.reconciliation_runs
                        WHERE reconciliation_id = 'recon_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_ops.reconciliation_mismatches (
                        mismatch_id,
                        reconciliation_id,
                        category,
                        local_value,
                        external_value,
                        severity,
                        explanation,
                        requires_manual_review
                    )
                    VALUES (
                        'mismatch_01j00000000000000000000001',
                        'recon_01j00000000000000000000001',
                        'position',
                        '10',
                        '9',
                        'high',
                        'local position differs from exchange state',
                        true
                    )
                    """
                )
            )
            inserted_mismatch = (
                await connection.execute(
                    text(
                        """
                        SELECT requires_manual_review, category, severity
                        FROM pmrp_ops.reconciliation_mismatches
                        WHERE mismatch_id = 'mismatch_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                run_table_exists,
                run_primary_key_columns,
                run_index_names,
                run_account_index_descending,
                bool(inserted_run[0]),
                int(inserted_run[1]),
                int(inserted_run[2]),
                int(inserted_run[3]),
                int(inserted_run[4]),
                bool(inserted_run[5]),
                mismatch_table_exists,
                mismatch_primary_key_columns,
                mismatch_foreign_key_names,
                mismatch_index_names,
                bool(inserted_mismatch[0]),
                str(inserted_mismatch[1]),
                str(inserted_mismatch[2]),
            )
    finally:
        await engine.dispose()


async def _assert_reconciliation_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_ops.reconciliation_mismatches (
            mismatch_id,
            reconciliation_id,
            category,
            severity,
            requires_manual_review
        )
        VALUES (
            'mismatch_01j00000000000000000000002',
            'recon_01j00000000000000000099999',
            'balance',
            'high',
            true
        )
        """
    )


async def _assert_reconciliation_repository_inserts_parent_before_mismatches() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    completed_at = datetime(2026, 7, 29, 12, tzinfo=UTC)
    result = ReconciliationResult(
        reconciliation_id="recon_repository_fk_test",
        exchange="kalshi",
        account_id=AccountId("acct_repository_fk_test"),
        started_at=completed_at - timedelta(seconds=1),
        completed_at=completed_at,
        status=ReconciliationStatus.MISMATCH,
        mismatches=(
            ReconciliationMismatch(
                mismatch_id="mismatch_repository_fk_test",
                category="balance",
                severity="high",
                requires_manual_review=True,
            ),
        ),
        open_orders_checked=0,
        positions_checked=0,
        balances_checked=1,
        fills_checked=0,
        trading_gate_released=False,
    )
    try:
        async with create_session_factory(engine)() as session:
            repository = ReconciliationResultRepository(session)
            await repository.add(result, initiated_by="operator")
            assert await repository.get(result.reconciliation_id) == result
    finally:
        await engine.dispose()


async def _assert_durable_reconciliation_holds_risk_gate() -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    session_factory = create_session_factory(engine)
    now = datetime(2026, 7, 29, 12, tzinfo=UTC)
    reconciliation_id = "recon_accounting_acceptance"
    report = build_reconciliation_result(
        reconciliation_id=reconciliation_id,
        exchange="kalshi",
        account_id=AccountId("acct_accounting_acceptance"),
        started_at=now - timedelta(seconds=1),
        completed_at=now,
        mismatches=(
            build_reconciliation_mismatch(
                reconciliation_id=reconciliation_id,
                category="balance",
                identity="USD",
                local_value=Decimal("10"),
                external_value=None,
                severity=RECONCILIATION_SEVERITY_UNKNOWN,
            ),
        ),
        balances_checked=1,
    )
    factory = PortfolioEventFactory(
        EventFactory(
            clock=FrozenClock(now),
            registry=default_event_type_registry(),
            identifier_generator=DeterministicEventIdentifierGenerator(event_counter=500),
        )
    )
    event = factory.build_reconciliation_event(report)
    workflow = ReconciliationEventWorkflow(
        unit_of_work_factory=lambda: SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory)
    )
    try:
        await workflow.persist(event, initiated_by="operator")
        async with SqlAlchemyPortfolioUnitOfWork(session_factory=session_factory) as unit:
            stored = await unit.reconciliation_results.get(reconciliation_id)
            assert stored == report
            assert stored is not None
            assert stored.status is ReconciliationStatus.UNKNOWN
            assert not stored.trading_gate_released
        async with engine.connect() as connection:
            publication = await connection.execute(
                text(
                    "SELECT e.event_type, e.payload = o.payload "
                    "FROM pmrp_event.canonical_events e "
                    "JOIN pmrp_event.outbox_messages o ON e.event_id = o.event_id "
                    "WHERE e.event_id = :event_id"
                ),
                {"event_id": str(event.envelope.event_id)},
            )
            assert tuple(publication.one()) == ("portfolio.mismatch_detected", True)
        intent = OrderIntent.model_validate(
            {
                "intent_id": "intent_accounting_acceptance",
                "strategy_id": "strat_accounting_acceptance",
                "market_id": "mkt_accounting_acceptance",
                "contract_id": "ctr_accounting_acceptance",
                "outcome_id": "out_yes",
                "side": Side.BUY,
                "quantity": "1",
                "limit_price": "0.5",
                "order_type": OrderType.LIMIT,
                "time_in_force": TimeInForce.GTC,
                "post_only": False,
                "reduce_only": False,
                "urgency": "0.5",
                "created_at": now,
                "expires_at": now + timedelta(seconds=5),
                "signal_ids": (),
                "correlation_id": "corr_accounting_acceptance",
                "idempotency_key": "idem-accounting-acceptance",
            }
        )
        evaluated = await ReconciliationHealthRule(max_state_age=timedelta(seconds=5)).evaluate(
            intent,
            RiskContext(
                evaluated_at=now,
                reconciliation_health=RiskReconciliationHealthState(
                    status=stored.status,
                    trading_gate_released=stored.trading_gate_released,
                    observed_at=stored.completed_at,
                    unresolved_mismatch_count=len(stored.mismatches),
                ),
            ),
        )
        assert not evaluated.passed
        assert evaluated.reason_code == RISK_RECONCILIATION_UNHEALTHY_STATUS_REASON
    finally:
        await engine.dispose()


async def _replay_simulation_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    str,
    bool,
    bool,
    int,
    int,
    bool,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    bool,
    int,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    bool,
    bool,
    bool,
    str,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            replay_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="replay_sessions",
            )
            replay_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.replay_sessions",
            )
            replay_index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="replay_sessions",
                expected_names=("ix_replay_sessions__state_created",),
            )
            replay_state_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%created_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_research'
                              AND tablename = 'replay_sessions'
                              AND indexname = 'ix_replay_sessions__state_created'
                            """
                        )
                    )
                ).scalar_one()
            )
            replay_result_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="replay_results",
            )
            replay_result_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.replay_results",
            )
            replay_result_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_research.replay_results",
                constraint_type="f",
            )
            simulation_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="simulation_sessions",
            )
            simulation_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.simulation_sessions",
            )
            simulation_foreign_key_names = await _constraint_names(
                connection,
                "pmrp_research.simulation_sessions",
                constraint_type="f",
            )
            simulation_index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="simulation_sessions",
                expected_names=("ix_simulation_sessions__state_created",),
            )
            simulation_state_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%created_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_research'
                              AND tablename = 'simulation_sessions'
                              AND indexname = 'ix_simulation_sessions__state_created'
                            """
                        )
                    )
                ).scalar_one()
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.replay_sessions (
                        replay_session_id,
                        dataset_id,
                        dataset_checksum,
                        starts_at,
                        ends_at,
                        speed,
                        deterministic,
                        random_seed,
                        event_ordering_policy_version,
                        strategy_versions,
                        model_versions,
                        configuration_hash,
                        code_commit,
                        dependency_lock_hash,
                        state,
                        created_at
                    )
                    VALUES (
                        'rpl_01j00000000000000000000001',
                        'dataset_basic_market',
                        'sha256:dataset',
                        '2026-07-29T12:00:00Z',
                        '2026-07-29T13:00:00Z',
                        10.000000000000000000,
                        true,
                        42,
                        'canonical-event-order-v1',
                        '{"strat_fed_value": "1.0.0"}'::jsonb,
                        '{"model_fed": "1.0.0"}'::jsonb,
                        'sha256:replay-config',
                        'abc1234',
                        'sha256:uv-lock',
                        'created',
                        '2026-07-29T12:00:00Z'
                    )
                    """
                )
            )
            inserted_replay = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            speed,
                            strategy_versions @> '{"strat_fed_value": "1.0.0"}'::jsonb,
                            model_versions @> '{"model_fed": "1.0.0"}'::jsonb,
                            processed_events,
                            rejected_events,
                            created_at IS NOT NULL
                        FROM pmrp_research.replay_sessions
                        WHERE replay_session_id = 'rpl_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.replay_results (
                        replay_session_id,
                        processed_events,
                        generated_signals,
                        generated_intents,
                        simulated_orders,
                        simulated_fills,
                        final_portfolio,
                        metrics,
                        result_checksum,
                        completed_at
                    )
                    VALUES (
                        'rpl_01j00000000000000000000001',
                        12,
                        3,
                        2,
                        2,
                        2,
                        '{"cash": "100.00"}'::jsonb,
                        '{"pnl": "1.23"}'::jsonb,
                        'sha256:replay-result',
                        '2026-07-29T13:00:00Z'
                    )
                    """
                )
            )
            inserted_replay_result = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            final_portfolio @> '{"cash": "100.00"}'::jsonb,
                            metrics @> '{"pnl": "1.23"}'::jsonb,
                            completed_at IS NOT NULL,
                            processed_events,
                            result_checksum
                        FROM pmrp_research.replay_results
                        WHERE replay_session_id = 'rpl_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.simulation_sessions (
                        simulation_session_id,
                        replay_session_id,
                        configuration,
                        configuration_hash,
                        state,
                        created_at,
                        result_checksum
                    )
                    VALUES (
                        'sim_01j00000000000000000000001',
                        'rpl_01j00000000000000000000001',
                        '{"fill_model": "deterministic"}'::jsonb,
                        'sha256:simulation-config',
                        'completed',
                        '2026-07-29T12:10:00Z',
                        'sha256:simulation-result'
                    )
                    """
                )
            )
            inserted_simulation = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            configuration @> '{"fill_model": "deterministic"}'::jsonb,
                            replay_session_id = 'rpl_01j00000000000000000000001',
                            result_checksum
                        FROM pmrp_research.simulation_sessions
                        WHERE simulation_session_id = 'sim_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                replay_table_exists,
                replay_primary_key_columns,
                replay_index_names,
                replay_state_index_descending,
                _numeric_18_text(inserted_replay[0]),
                bool(inserted_replay[1]),
                bool(inserted_replay[2]),
                int(inserted_replay[3]),
                int(inserted_replay[4]),
                bool(inserted_replay[5]),
                replay_result_table_exists,
                replay_result_primary_key_columns,
                replay_result_foreign_key_names,
                bool(inserted_replay_result[0]),
                bool(inserted_replay_result[1]),
                bool(inserted_replay_result[2]),
                int(inserted_replay_result[3]),
                str(inserted_replay_result[4]),
                simulation_table_exists,
                simulation_primary_key_columns,
                simulation_foreign_key_names,
                simulation_index_names,
                simulation_state_index_descending,
                bool(inserted_simulation[0]),
                bool(inserted_simulation[1]),
                str(inserted_simulation[2]),
            )
    finally:
        await engine.dispose()


async def _assert_replay_simulation_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.replay_results (
            replay_session_id,
            processed_events,
            generated_signals,
            generated_intents,
            simulated_orders,
            simulated_fills,
            final_portfolio,
            metrics,
            result_checksum,
            completed_at
        )
        VALUES (
            'rpl_01j00000000000000000099999',
            1,
            0,
            0,
            0,
            0,
            '{}'::jsonb,
            '{}'::jsonb,
            'sha256:orphan-replay-result',
            '2026-07-29T13:00:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.simulation_sessions (
            simulation_session_id,
            replay_session_id,
            configuration,
            configuration_hash,
            state,
            created_at
        )
        VALUES (
            'sim_01j00000000000000000099999',
            'rpl_01j00000000000000000099999',
            '{}'::jsonb,
            'sha256:orphan-simulation',
            'created',
            '2026-07-29T12:10:00Z'
        )
        """
    )


async def _market_relationships_state() -> tuple[
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    str,
    bool,
    bool,
    str,
    int,
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            table_exists = await _table_exists(
                connection,
                schema_name="pmrp_research",
                table_name="market_relationships",
            )
            primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_research.market_relationships",
            )
            unique_constraint_names = await _constraint_names(
                connection,
                "pmrp_research.market_relationships",
                constraint_type="u",
            )
            check_constraint_names = await _check_constraint_names(
                connection,
                "pmrp_research.market_relationships",
            )
            index_names = await _index_names(
                connection,
                schema_name="pmrp_research",
                table_name="market_relationships",
                expected_names=("ix_market_relationships__source_target",),
            )

            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_research.market_relationships (
                        relationship_id,
                        source_market_id,
                        target_market_id,
                        relationship_type,
                        confidence,
                        valid_from,
                        evidence,
                        validator_version,
                        settlement_rule_match,
                        human_review_status,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        'rel_01j00000000000000000000001',
                        'mkt_01j00000000000000000000001',
                        'mkt_01j00000000000000000000002',
                        'equivalent',
                        0.870000000000000000,
                        '2026-07-29T12:45:00Z',
                        '["same-resolution-rule", "same-threshold"]'::jsonb,
                        'relationship-validator-v1',
                        true,
                        'approved',
                        '2026-07-29T12:45:00Z',
                        '2026-07-29T12:45:00Z'
                    )
                    """
                )
            )
            inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            confidence,
                            evidence @> '["same-resolution-rule"]'::jsonb,
                            settlement_rule_match,
                            human_review_status,
                            aggregate_version,
                            created_at IS NOT NULL,
                            updated_at IS NOT NULL
                        FROM pmrp_research.market_relationships
                        WHERE relationship_id = 'rel_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                table_exists,
                primary_key_columns,
                unique_constraint_names,
                check_constraint_names,
                index_names,
                _numeric_18_text(inserted[0]),
                bool(inserted[1]),
                bool(inserted[2]),
                str(inserted[3]),
                int(inserted[4]),
                bool(inserted[5]),
                bool(inserted[6]),
            )
    finally:
        await engine.dispose()


async def _assert_market_relationship_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.market_relationships (
            relationship_id,
            source_market_id,
            target_market_id,
            relationship_type,
            confidence,
            valid_from,
            evidence,
            validator_version,
            created_at,
            updated_at
        )
        VALUES (
            'rel_01j00000000000000000000002',
            'mkt_01j00000000000000000000001',
            'mkt_01j00000000000000000000002',
            'equivalent',
            0.900000000000000000,
            '2026-07-29T12:46:00Z',
            '["duplicate relationship"]'::jsonb,
            'relationship-validator-v1',
            '2026-07-29T12:46:00Z',
            '2026-07-29T12:46:00Z'
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_research.market_relationships (
            relationship_id,
            source_market_id,
            target_market_id,
            relationship_type,
            confidence,
            valid_from,
            evidence,
            validator_version,
            created_at,
            updated_at
        )
        VALUES (
            'rel_01j00000000000000000000003',
            'mkt_01j00000000000000000000003',
            'mkt_01j00000000000000000000004',
            'correlated',
            1.200000000000000000,
            '2026-07-29T12:47:00Z',
            '["invalid confidence"]'::jsonb,
            'relationship-validator-v1',
            '2026-07-29T12:47:00Z',
            '2026-07-29T12:47:00Z'
        )
        """
    )


async def _health_audit_state() -> tuple[
    bool,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
    bool,
    bool,
    bool,
    bool,
    bool,
    int,
    bool,
    bool,
    tuple[str, ...],
    bool,
    tuple[str, ...],
    bool,
    str,
    str,
    bool,
    bool,
]:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.begin() as connection:
            adapter_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_ops",
                table_name="adapter_health_snapshots",
            )
            adapter_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_ops.adapter_health_snapshots",
            )
            adapter_partitioned = await _partitioned_table_exists(
                connection,
                "pmrp_ops.adapter_health_snapshots",
            )
            adapter_index_names = await _index_names(
                connection,
                schema_name="pmrp_ops",
                table_name="adapter_health_snapshots",
                expected_names=("ix_adapter_health__exchange_time",),
            )
            adapter_index_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT indexdef LIKE '%captured_at DESC%'
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_ops'
                              AND tablename = 'adapter_health_snapshots'
                              AND indexname = 'ix_adapter_health__exchange_time'
                            """
                        )
                    )
                ).scalar_one()
            )
            audit_table_exists = await _table_exists(
                connection,
                schema_name="pmrp_audit",
                table_name="operator_audit_records",
            )
            audit_primary_key_columns = await _primary_key_columns(
                connection,
                "pmrp_audit.operator_audit_records",
            )
            audit_partitioned = await _partitioned_table_exists(
                connection,
                "pmrp_audit.operator_audit_records",
            )
            audit_index_names = await _index_names(
                connection,
                schema_name="pmrp_audit",
                table_name="operator_audit_records",
                expected_names=(
                    "ix_operator_audit__actor_time",
                    "ix_operator_audit__scope_time",
                ),
            )
            audit_indexes_descending = bool(
                (
                    await connection.execute(
                        text(
                            """
                            SELECT bool_and(indexdef LIKE '%requested_at DESC%')
                            FROM pg_indexes
                            WHERE schemaname = 'pmrp_audit'
                              AND tablename = 'operator_audit_records'
                              AND indexname IN (
                                  'ix_operator_audit__actor_time',
                                  'ix_operator_audit__scope_time'
                              )
                            """
                        )
                    )
                ).scalar_one()
            )

            await _create_adapter_health_snapshot_test_partition(connection)
            await _create_operator_audit_record_test_partition(connection)
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_ops.adapter_health_snapshots (
                        captured_at,
                        exchange,
                        environment,
                        status,
                        connected,
                        authenticated,
                        subscriptions_active,
                        last_message_at,
                        last_heartbeat_at,
                        last_reconciliation_at,
                        market_data_fresh,
                        trading_gate_open,
                        reconnect_attempts,
                        message
                    )
                    VALUES (
                        '2026-07-29T12:50:00Z',
                        'kalshi',
                        'paper',
                        'healthy',
                        true,
                        true,
                        true,
                        '2026-07-29T12:49:55Z',
                        '2026-07-29T12:49:58Z',
                        '2026-07-29T12:45:00Z',
                        true,
                        true,
                        0,
                        'connected'
                    )
                    """
                )
            )
            adapter_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            status,
                            connected,
                            authenticated,
                            subscriptions_active,
                            market_data_fresh,
                            trading_gate_open,
                            reconnect_attempts,
                            last_heartbeat_at IS NOT NULL
                        FROM pmrp_ops.adapter_health_snapshots
                        WHERE captured_at = '2026-07-29T12:50:00Z'
                          AND exchange = 'kalshi'
                          AND environment = 'paper'
                        """
                    )
                )
            ).one()
            await connection.execute(
                text(
                    """
                    INSERT INTO pmrp_audit.operator_audit_records (
                        requested_at,
                        audit_id,
                        actor,
                        action,
                        scope,
                        scope_id,
                        result,
                        reason,
                        correlation_id,
                        request_id,
                        idempotency_key,
                        source_ip_hash,
                        request_hash
                    )
                    VALUES (
                        '2026-07-29T12:51:00Z',
                        'audit_01j00000000000000000000001',
                        'operator',
                        'kill_switch.activate',
                        'global',
                        NULL,
                        'accepted',
                        'manual risk control',
                        'corr_01j00000000000000000000001',
                        'req_01j00000000000000000000001',
                        'idem_01j00000000000000000000002',
                        'sha256:source-ip-hash',
                        'sha256:operator-request'
                    )
                    """
                )
            )
            audit_inserted = (
                await connection.execute(
                    text(
                        """
                        SELECT
                            actor,
                            result,
                            completed_at IS NULL,
                            request_hash = 'sha256:operator-request'
                        FROM pmrp_audit.operator_audit_records
                        WHERE requested_at = '2026-07-29T12:51:00Z'
                          AND audit_id = 'audit_01j00000000000000000000001'
                        """
                    )
                )
            ).one()
            return (
                adapter_table_exists,
                adapter_primary_key_columns,
                adapter_partitioned,
                adapter_index_names,
                adapter_index_descending,
                str(adapter_inserted[0]),
                bool(adapter_inserted[1]),
                bool(adapter_inserted[2]),
                bool(adapter_inserted[3]),
                bool(adapter_inserted[4]),
                bool(adapter_inserted[5]),
                int(adapter_inserted[6]),
                bool(adapter_inserted[7]),
                audit_table_exists,
                audit_primary_key_columns,
                audit_partitioned,
                audit_index_names,
                audit_indexes_descending,
                str(audit_inserted[0]),
                str(audit_inserted[1]),
                bool(audit_inserted[2]),
                bool(audit_inserted[3]),
            )
    finally:
        await engine.dispose()


async def _assert_health_audit_constraints() -> None:
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_ops.adapter_health_snapshots (
            captured_at,
            exchange,
            environment,
            status,
            connected,
            authenticated,
            subscriptions_active,
            market_data_fresh,
            trading_gate_open,
            reconnect_attempts
        )
        VALUES (
            '2026-07-29T12:50:00Z',
            'kalshi',
            'paper',
            'healthy',
            true,
            true,
            true,
            true,
            true,
            0
        )
        """
    )
    await _assert_integrity_error(
        """
        INSERT INTO pmrp_audit.operator_audit_records (
            requested_at,
            audit_id,
            actor,
            action,
            scope,
            result,
            correlation_id
        )
        VALUES (
            '2026-07-29T12:51:00Z',
            'audit_01j00000000000000000000001',
            'operator',
            'kill_switch.activate',
            'global',
            'accepted',
            'corr_01j00000000000000000000001'
        )
        """
    )


async def _create_raw_exchange_record_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_raw.exchange_records_2026_07
            PARTITION OF pmrp_raw.exchange_records
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_canonical_event_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_event.canonical_events_2026_07
            PARTITION OF pmrp_event.canonical_events
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_trade_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_market.trades_2026_07
            PARTITION OF pmrp_market.trades
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_signal_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_research.signals_2026_07
            PARTITION OF pmrp_research.signals
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_feature_snapshot_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_research.feature_snapshots_2026_07
            PARTITION OF pmrp_research.feature_snapshots
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_fill_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_execution.fills_2026_07
            PARTITION OF pmrp_execution.fills
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_risk_decision_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_risk.risk_decisions_2026_07
            PARTITION OF pmrp_risk.risk_decisions
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_adapter_health_snapshot_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_ops.adapter_health_snapshots_2026_07
            PARTITION OF pmrp_ops.adapter_health_snapshots
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _create_operator_audit_record_test_partition(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pmrp_audit.operator_audit_records_2026_07
            PARTITION OF pmrp_audit.operator_audit_records
            FOR VALUES FROM ('2026-07-01T00:00:00Z') TO ('2026-08-01T00:00:00Z')
            """
        )
    )


async def _table_exists(
    connection: AsyncConnection,
    table_name: str,
    *,
    schema_name: str = "pmrp_core",
) -> bool:
    return bool(
        (
            await connection.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.tables
                        WHERE table_schema = :schema_name
                          AND table_name = :table_name
                    )
                    """
                ),
                {"schema_name": schema_name, "table_name": table_name},
            )
        ).scalar_one()
    )


async def _partitioned_table_exists(connection: AsyncConnection, table_name: str) -> bool:
    return bool(
        (
            await connection.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM pg_partitioned_table
                        WHERE partrelid = CAST(:table_name AS regclass)
                          AND partstrat = 'r'
                    )
                    """
                ),
                {"table_name": table_name},
            )
        ).scalar_one()
    )


async def _primary_key_columns(connection: AsyncConnection, table_name: str) -> tuple[str, ...]:
    return tuple(
        str(row[0])
        for row in await connection.execute(
            text(
                """
                SELECT a.attname
                FROM pg_index i
                JOIN pg_attribute a
                  ON a.attrelid = i.indrelid
                 AND a.attnum = ANY(i.indkey)
                WHERE i.indrelid = CAST(:table_name AS regclass)
                  AND i.indisprimary
                ORDER BY array_position(i.indkey, a.attnum)
                """
            ),
            {"table_name": table_name},
        )
    )


async def _check_constraint_names(connection: AsyncConnection, table_name: str) -> tuple[str, ...]:
    return tuple(
        str(row[0])
        for row in await connection.execute(
            text(
                """
                SELECT conname
                FROM pg_constraint
                WHERE conrelid = CAST(:table_name AS regclass)
                  AND contype = 'c'
                ORDER BY conname
                """
            ),
            {"table_name": table_name},
        )
    )


async def _constraint_names(
    connection: AsyncConnection,
    table_name: str,
    *,
    constraint_type: str,
) -> tuple[str, ...]:
    return tuple(
        str(row[0])
        for row in await connection.execute(
            text(
                """
                SELECT conname
                FROM pg_constraint
                WHERE conrelid = CAST(:table_name AS regclass)
                  AND contype::text = :constraint_type
                ORDER BY conname
                """
            ),
            {"table_name": table_name, "constraint_type": constraint_type},
        )
    )


async def _index_names(
    connection: AsyncConnection,
    *,
    schema_name: str,
    table_name: str,
    expected_names: tuple[str, ...],
) -> tuple[str, ...]:
    statement = text(
        """
        SELECT indexname
        FROM pg_indexes
        WHERE schemaname = :schema_name
          AND tablename = :table_name
          AND indexname IN :expected_names
        ORDER BY indexname
        """
    ).bindparams(bindparam("expected_names", expanding=True))
    result = await connection.execute(
        statement,
        {
            "schema_name": schema_name,
            "table_name": table_name,
            "expected_names": expected_names,
        },
    )
    return tuple(str(row[0]) for row in result)


async def _assert_integrity_error(
    statement: str,
    parameters: Mapping[str, object] | None = None,
) -> None:
    engine = create_database_engine(
        database_config_from_environment(os.environ, fallback_url=None),
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                with pytest.raises(IntegrityError):
                    await connection.execute(text(statement), parameters or {})
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


def _numeric_18_text(value: object) -> str:
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return format(value, ".18f")


async def _schemas_for_connection(connection: AsyncConnection) -> tuple[str, ...]:
    statement = text(
        """
        SELECT schema_name
        FROM information_schema.schemata
        WHERE schema_name IN :schema_names
        ORDER BY schema_name
        """
    ).bindparams(bindparam("schema_names", expanding=True))
    result = await connection.execute(statement, {"schema_names": LOGICAL_SCHEMAS})
    found = {str(row[0]) for row in result}
    return tuple(schema_name for schema_name in LOGICAL_SCHEMAS if schema_name in found)
