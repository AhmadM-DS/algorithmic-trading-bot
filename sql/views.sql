SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

IF SCHEMA_ID('report') IS NULL
    EXEC('CREATE SCHEMA report AUTHORIZATION dbo');
GO

-- Walks each correction chain back to the original fill, so every current
-- row keeps the Alpaca fill ID the audit matches on.
CREATE OR ALTER VIEW dbo.v_trades_current
AS
WITH chain AS
(
    SELECT trade_id, trade_id AS root_trade_id, alpaca_fill_id AS root_alpaca_fill_id
    FROM dbo.trades
    WHERE corrects_trade_id IS NULL

    UNION ALL

    SELECT c.trade_id, chain.root_trade_id, chain.root_alpaca_fill_id
    FROM dbo.trades c
    JOIN chain ON c.corrects_trade_id = chain.trade_id
)
SELECT
    t.trade_id,
    chain.root_trade_id,
    chain.root_alpaca_fill_id AS alpaca_fill_id,
    t.side,
    t.quantity,
    t.filled_at,
    t.fill_price,
    t.time_frame,
    t.exit_reason,
    t.position_id,
    t.order_id,
    CAST(CASE WHEN t.corrects_trade_id IS NULL THEN 0 ELSE 1 END AS BIT) AS is_correction
FROM dbo.trades t
JOIN chain ON chain.trade_id = t.trade_id
WHERE NOT EXISTS (SELECT 1 FROM dbo.trades newer WHERE newer.corrects_trade_id = t.trade_id);
GO

CREATE OR ALTER VIEW dbo.v_open_positions
AS
SELECT
    p.position_id,
    p.strategy_id,
    s.strategy,
    p.ticker_id,
    tk.ticker,
    p.time_frame,
    p.holding_type,
    p.opened_at,
    p.entry_quantity,
    p.avg_entry_price,
    ISNULL(f.shares_bought, 0) AS shares_bought,
    ISNULL(f.shares_sold, 0) AS shares_sold,
    ISNULL(f.shares_bought, 0) - ISNULL(f.shares_sold, 0) AS shares_held
FROM dbo.positions p
JOIN dbo.strategies s ON s.strategy_id = p.strategy_id
JOIN dbo.tickers tk ON tk.ticker_id = p.ticker_id
LEFT JOIN
(
    SELECT
        position_id,
        SUM(CASE WHEN side = 'buy'  THEN quantity ELSE 0 END) AS shares_bought,
        SUM(CASE WHEN side = 'sell' THEN quantity ELSE 0 END) AS shares_sold
    FROM dbo.v_trades_current
    GROUP BY position_id
) f ON f.position_id = p.position_id
WHERE p.[status] = 'open';
GO

-- The trading day is an Eastern-time date, so this is the one bot view that
-- converts from UTC.
CREATE OR ALTER VIEW dbo.v_strategy_daily_pnl
AS
SELECT
    p.strategy_id,
    s.strategy,
    p.holding_type,
    CAST(p.closed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS DATE) AS trade_date_et,
    COUNT(*) AS positions_closed,
    SUM(CASE WHEN p.realized_pnl > 0 THEN 1 ELSE 0 END) AS winning_positions,
    SUM(p.realized_pnl) AS realized_pnl
FROM dbo.positions p
JOIN dbo.strategies s ON s.strategy_id = p.strategy_id
WHERE p.[status] = 'closed'
GROUP BY
    p.strategy_id,
    s.strategy,
    p.holding_type,
    CAST(p.closed_at AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS DATE);
GO

CREATE OR ALTER VIEW dbo.v_order_fill_mismatches
AS
SELECT
    o.order_id,
    o.alpaca_order_id,
    o.client_order_id,
    o.[status],
    o.filled_quantity,
    ISNULL(f.quantity_in_trades, 0) AS quantity_in_trades,
    o.filled_quantity - ISNULL(f.quantity_in_trades, 0) AS difference
FROM dbo.orders o
LEFT JOIN
(
    SELECT order_id, SUM(quantity) AS quantity_in_trades
    FROM dbo.v_trades_current
    GROUP BY order_id
) f ON f.order_id = o.order_id
WHERE o.filled_quantity <> ISNULL(f.quantity_in_trades, 0);
GO

CREATE OR ALTER VIEW dbo.v_open_audit_failures
AS
SELECT
    audit_id,
    audit_date,
    audit_type,
    run_at,
    fills_at_alpaca,
    fills_in_db,
    missing_in_db,
    missing_at_alpaca,
    notes
FROM dbo.audit_log
WHERE [status] = 'fail'
  AND resolved_at IS NULL;
GO

CREATE OR ALTER VIEW dbo.v_ticker_stats
AS
SELECT
    tk.ticker_id,
    tk.ticker,
    tk.first_seen,
    tk.is_active,
    tk.fill_override,
    ISNULL(w.days_appeared, 0) AS days_appeared,
    ISNULL(w.days_selected, 0) AS days_selected,
    w.last_appeared,
    ISNULL(p.closed_positions, 0) AS closed_positions,
    ISNULL(p.profitable_trades, 0) AS profitable_trades,
    ISNULL(p.total_realized_pnl, 0) AS total_realized_pnl,
    CAST(CAST(p.profitable_trades AS DECIMAL(9,4)) / NULLIF(p.closed_positions, 0) AS DECIMAL(5,4)) AS win_rate
FROM dbo.tickers tk
LEFT JOIN
(
    SELECT
        ticker_id,
        COUNT(DISTINCT [date]) AS days_appeared,
        COUNT(DISTINCT CASE WHEN selected = 1 THEN [date] END) AS days_selected,
        MAX([date]) AS last_appeared
    FROM dbo.watchlist_history
    GROUP BY ticker_id
) w ON w.ticker_id = tk.ticker_id
LEFT JOIN
(
    SELECT
        ticker_id,
        COUNT(*) AS closed_positions,
        SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS profitable_trades,
        SUM(realized_pnl) AS total_realized_pnl
    FROM dbo.positions
    WHERE [status] = 'closed'
    GROUP BY ticker_id
) p ON p.ticker_id = tk.ticker_id;
GO

-- ML-6: one label per buy. Actual labels come from the closed live position (derived, so never stored);
-- simulated ones are what the shadow labeler wrote on a shadow buy. A win (1) is a P/L above 0 after costs.
CREATE OR ALTER VIEW dbo.v_signal_labels
AS
SELECT
    s.signal_id,
    s.strategy_id,
    s.ticker_id,
    s.generated_at,
    p.realized_pnl AS label_pnl,
    CASE WHEN p.realized_pnl > 0 THEN 1 ELSE 0 END AS label,
    CAST('actual' AS NVARCHAR(10)) AS label_source,
    CAST(NULL AS NVARCHAR(20)) AS label_version
FROM dbo.signals s
JOIN dbo.positions p ON p.signal_id = s.signal_id
WHERE s.side = 'buy' AND p.[status] = 'closed'

UNION ALL

SELECT
    s.signal_id,
    s.strategy_id,
    s.ticker_id,
    s.generated_at,
    s.label_pnl,
    CASE WHEN s.label_pnl > 0 THEN 1 ELSE 0 END,
    s.label_source,
    s.label_version
FROM dbo.signals s
WHERE s.side = 'buy' AND s.label_pnl IS NOT NULL;
GO

-- ML-4 / ML-9: the training table, one row per signal with a column per feature of FEATURE_NAMES (a unit test
-- pins the list), its label, and for a shadow buy with none, why (label_status). A feature that wasn't saved is NULL.
-- Strategy features (strategy.*) are left out.
CREATE OR ALTER VIEW dbo.v_training_signals
AS
SELECT
    s.signal_id,
    s.generated_at,
    s.strategy_id,
    s.ticker_id,
    s.side,
    s.time_frame,
    s.holding_type,
    s.strategy_version,
    s.feature_version,
    s.model_version,
    s.probability,
    s.taken,
    sr.code AS skip_reason,
    f.[entry_price],
    f.[gap],
    f.[lag_seconds],
    f.[minutes_since_open],
    f.[missing_candles_20],
    f.[open_positions],
    f.[popular],
    f.[relative_volume_20],
    f.[return_1],
    f.[return_20],
    f.[return_5],
    f.[reward_to_risk],
    f.[screened],
    f.[spy_day_return],
    f.[spy_return_1],
    f.[spy_return_20],
    f.[spy_return_5],
    f.[stop_distance],
    f.[strategy_open_positions],
    f.[strategy_pnl_today],
    f.[target_distance],
    f.[time_of_day],
    f.[volatility_20],
    f.[weekday],
    l.label_pnl,
    l.label,
    l.label_source,
    l.label_version,
    s.label_status
FROM dbo.signals s
LEFT JOIN dbo.skip_reasons sr ON sr.skip_reason_id = s.primary_skip_reason_id
LEFT JOIN
(
    SELECT
        signal_id,
        MAX(CASE WHEN [name] = 'entry_price' THEN [value] END) AS [entry_price],
        MAX(CASE WHEN [name] = 'gap' THEN [value] END) AS [gap],
        MAX(CASE WHEN [name] = 'lag_seconds' THEN [value] END) AS [lag_seconds],
        MAX(CASE WHEN [name] = 'minutes_since_open' THEN [value] END) AS [minutes_since_open],
        MAX(CASE WHEN [name] = 'missing_candles_20' THEN [value] END) AS [missing_candles_20],
        MAX(CASE WHEN [name] = 'open_positions' THEN [value] END) AS [open_positions],
        MAX(CASE WHEN [name] = 'popular' THEN [value] END) AS [popular],
        MAX(CASE WHEN [name] = 'relative_volume_20' THEN [value] END) AS [relative_volume_20],
        MAX(CASE WHEN [name] = 'return_1' THEN [value] END) AS [return_1],
        MAX(CASE WHEN [name] = 'return_20' THEN [value] END) AS [return_20],
        MAX(CASE WHEN [name] = 'return_5' THEN [value] END) AS [return_5],
        MAX(CASE WHEN [name] = 'reward_to_risk' THEN [value] END) AS [reward_to_risk],
        MAX(CASE WHEN [name] = 'screened' THEN [value] END) AS [screened],
        MAX(CASE WHEN [name] = 'spy_day_return' THEN [value] END) AS [spy_day_return],
        MAX(CASE WHEN [name] = 'spy_return_1' THEN [value] END) AS [spy_return_1],
        MAX(CASE WHEN [name] = 'spy_return_20' THEN [value] END) AS [spy_return_20],
        MAX(CASE WHEN [name] = 'spy_return_5' THEN [value] END) AS [spy_return_5],
        MAX(CASE WHEN [name] = 'stop_distance' THEN [value] END) AS [stop_distance],
        MAX(CASE WHEN [name] = 'strategy_open_positions' THEN [value] END) AS [strategy_open_positions],
        MAX(CASE WHEN [name] = 'strategy_pnl_today' THEN [value] END) AS [strategy_pnl_today],
        MAX(CASE WHEN [name] = 'target_distance' THEN [value] END) AS [target_distance],
        MAX(CASE WHEN [name] = 'time_of_day' THEN [value] END) AS [time_of_day],
        MAX(CASE WHEN [name] = 'volatility_20' THEN [value] END) AS [volatility_20],
        MAX(CASE WHEN [name] = 'weekday' THEN [value] END) AS [weekday]
    FROM dbo.signal_features
    GROUP BY signal_id
) f ON f.signal_id = s.signal_id
LEFT JOIN dbo.v_signal_labels l ON l.signal_id = s.signal_id;
GO

-- ML-18: how often each feature of a version is missing. The names are listed here, per version (a new version adds
-- its whole list), so a feature that is never saved still shows (rate 1.0). Sells have no stop / target features by
-- design, so those rates include them.
CREATE OR ALTER VIEW dbo.v_feature_missing_rates
AS
WITH feature_names AS
(
    SELECT feature_version, [name]
    FROM (VALUES
        ('1.0.0', 'entry_price'),
        ('1.0.0', 'gap'),
        ('1.0.0', 'minutes_since_open'),
        ('1.0.0', 'relative_volume_20'),
        ('1.0.0', 'return_1'),
        ('1.0.0', 'return_20'),
        ('1.0.0', 'return_5'),
        ('1.0.0', 'reward_to_risk'),
        ('1.0.0', 'stop_distance'),
        ('1.0.0', 'target_distance'),
        ('1.0.0', 'time_of_day'),
        ('1.0.0', 'volatility_20'),
        ('1.0.0', 'weekday'),
        ('1.1.0', 'entry_price'),
        ('1.1.0', 'gap'),
        ('1.1.0', 'lag_seconds'),
        ('1.1.0', 'minutes_since_open'),
        ('1.1.0', 'missing_candles_20'),
        ('1.1.0', 'open_positions'),
        ('1.1.0', 'popular'),
        ('1.1.0', 'relative_volume_20'),
        ('1.1.0', 'return_1'),
        ('1.1.0', 'return_20'),
        ('1.1.0', 'return_5'),
        ('1.1.0', 'reward_to_risk'),
        ('1.1.0', 'screened'),
        ('1.1.0', 'spy_day_return'),
        ('1.1.0', 'spy_return_1'),
        ('1.1.0', 'spy_return_20'),
        ('1.1.0', 'spy_return_5'),
        ('1.1.0', 'stop_distance'),
        ('1.1.0', 'strategy_open_positions'),
        ('1.1.0', 'strategy_pnl_today'),
        ('1.1.0', 'target_distance'),
        ('1.1.0', 'time_of_day'),
        ('1.1.0', 'volatility_20'),
        ('1.1.0', 'weekday')
    ) v (feature_version, [name])
),
built AS
(
    SELECT feature_version, COUNT(*) AS signals
    FROM dbo.signals
    WHERE feature_version IS NOT NULL
    GROUP BY feature_version
),
saved AS
(
    SELECT s.feature_version, sf.[name], COUNT(*) AS saved
    FROM dbo.signal_features sf
    JOIN dbo.signals s ON s.signal_id = sf.signal_id
    WHERE s.feature_version IS NOT NULL
    GROUP BY s.feature_version, sf.[name]
)
SELECT
    n.feature_version,
    n.[name],
    ISNULL(b.signals, 0) AS signals,
    ISNULL(v.saved, 0) AS saved,
    CASE WHEN b.signals IS NULL THEN NULL ELSE 1.0 - CAST(ISNULL(v.saved, 0) AS FLOAT) / b.signals END AS missing_rate
FROM feature_names n
LEFT JOIN built b ON b.feature_version = n.feature_version
LEFT JOIN saved v ON v.feature_version = n.feature_version AND v.[name] = n.[name];
GO

-- A view grant skips the column checks on the tables beneath it, so views that show profit are never granted.
GRANT SELECT ON dbo.v_trades_current TO claude_reader_role;
GRANT SELECT ON dbo.v_open_positions TO claude_reader_role;
GRANT SELECT ON dbo.v_order_fill_mismatches TO claude_reader_role;
GRANT SELECT ON dbo.v_open_audit_failures TO claude_reader_role;
GRANT SELECT ON dbo.v_feature_missing_rates TO claude_reader_role;
GO
