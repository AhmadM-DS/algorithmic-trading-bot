-- Required for the filtered (WHERE) indexes; sqlcmd turns QUOTED_IDENTIFIER off by default.
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

CREATE TABLE strategies
(
    strategy_id          INT IDENTITY(1,1) NOT NULL,
    strategy             NVARCHAR(50)  NOT NULL,
    time_frame           NVARCHAR(10)  NOT NULL,
    default_holding_type NVARCHAR(10)  NOT NULL,
    budget               DECIMAL(19,4) NOT NULL,
    updated_at           DATETIME2     NOT NULL CONSTRAINT df_strategies_updated_at DEFAULT SYSUTCDATETIME(),
    mode                 NVARCHAR(10)  NOT NULL,
    budget_set_at        DATETIME2     NOT NULL CONSTRAINT df_strategies_budget_set_at DEFAULT SYSUTCDATETIME(),
    CONSTRAINT pk_strategies PRIMARY KEY (strategy_id),
    CONSTRAINT uq_strategies_strategy UNIQUE (strategy),
    CONSTRAINT ck_strategies_default_holding_type CHECK (default_holding_type IN ('day', 'swing')),
    CONSTRAINT ck_strategies_budget CHECK (budget >= 0),
    CONSTRAINT ck_strategies_mode CHECK (mode IN ('off', 'shadow', 'live'))
);
GO

CREATE TABLE tickers
(
    ticker_id  INT IDENTITY(1,1) NOT NULL,
    ticker     NVARCHAR(10) NOT NULL,
    first_seen DATE         NOT NULL,
    is_active  BIT          NOT NULL CONSTRAINT df_tickers_is_active DEFAULT 1,
    fill_override BIT       NULL,
    CONSTRAINT pk_tickers PRIMARY KEY (ticker_id),
    CONSTRAINT uq_tickers_ticker UNIQUE (ticker)
);
GO

CREATE TABLE payment_methods
(
    payment_method_id INT IDENTITY(1,1) NOT NULL,
    payment_used      NVARCHAR(50) NOT NULL,
    CONSTRAINT pk_payment_methods PRIMARY KEY (payment_method_id),
    CONSTRAINT uq_payment_methods_payment_used UNIQUE (payment_used)
);
GO

CREATE TABLE skip_reasons
(
    skip_reason_id INT           NOT NULL,
    code           NVARCHAR(50)  NOT NULL,
    [description]  NVARCHAR(250) NOT NULL,
    [priority]     INT           NOT NULL,
    CONSTRAINT pk_skip_reasons PRIMARY KEY (skip_reason_id),
    CONSTRAINT uq_skip_reasons_code UNIQUE (code),
    CONSTRAINT uq_skip_reasons_priority UNIQUE ([priority])
);
GO

CREATE TABLE signals
(
    signal_id        INT IDENTITY(1,1) NOT NULL,
    side             NVARCHAR(5)   NOT NULL,
    time_frame       NVARCHAR(10)  NOT NULL,
    holding_type     NVARCHAR(10)  NOT NULL,
    quantity         INT           NOT NULL,
    stop_price       DECIMAL(19,4) NULL,
    target_price     DECIMAL(19,4) NULL,
    reason           NVARCHAR(256) NOT NULL,
    generated_at     DATETIME2     NOT NULL,
    taken            BIT           NOT NULL,
    [source]         NVARCHAR(10)  NOT NULL,
    strategy_version NVARCHAR(20)  NOT NULL,
    git_commit       NVARCHAR(40)  NOT NULL,
    market_data_plan NVARCHAR(20)  NOT NULL,
    data_feed        NVARCHAR(20)  NOT NULL,
    model_version    NVARCHAR(20)  NULL,
    probability      DECIMAL(5,4)  NULL,
    label_pnl        DECIMAL(19,4) NULL,
    label_source     NVARCHAR(10)  NULL,
    strategy_id      INT           NOT NULL,
    ticker_id        INT           NOT NULL,
    primary_skip_reason_id INT     NULL,
    feature_version  NVARCHAR(20)  NULL,
    label_version    NVARCHAR(20)  NULL,
    label_status     NVARCHAR(20)  NULL,
    label_exit       NVARCHAR(20)  NULL,
    CONSTRAINT pk_signals PRIMARY KEY (signal_id),
    CONSTRAINT fk_signals_strategy_id FOREIGN KEY (strategy_id) REFERENCES strategies (strategy_id),
    CONSTRAINT fk_signals_ticker_id   FOREIGN KEY (ticker_id)   REFERENCES tickers (ticker_id),
    CONSTRAINT fk_signals_primary_skip_reason_id FOREIGN KEY (primary_skip_reason_id) REFERENCES skip_reasons (skip_reason_id),
    CONSTRAINT ck_signals_side         CHECK (side IN ('buy', 'sell')),
    CONSTRAINT ck_signals_holding_type CHECK (holding_type IN ('day', 'swing')),
    CONSTRAINT ck_signals_quantity     CHECK (quantity >= 0),
    CONSTRAINT ck_signals_source       CHECK ([source] IN ('live', 'backtest')),
    CONSTRAINT ck_signals_probability  CHECK (probability BETWEEN 0 AND 1),
    CONSTRAINT ck_signals_label_source CHECK (label_source IN ('actual', 'simulated')),
    CONSTRAINT ck_signals_label_status CHECK (label_status IN ('skipped', 'given_up')),
    CONSTRAINT ck_signals_label_or_status CHECK (label_pnl IS NULL OR label_status IS NULL),
    CONSTRAINT ck_signals_label_exit CHECK (label_exit IN ('stop_loss', 'take_profit', 'end_of_day')),
    CONSTRAINT ck_signals_label_exit_needs_label CHECK (label_exit IS NULL OR label_pnl IS NOT NULL),

    CONSTRAINT ck_signals_taken_primary_skip_reason CHECK (
        (taken = 1 AND primary_skip_reason_id IS NULL) OR (taken = 0 AND primary_skip_reason_id IS NOT NULL)
    )
);
GO

CREATE INDEX ix_signals_strategy_id_generated_at ON signals (strategy_id, generated_at);
CREATE INDEX ix_signals_ticker_id ON signals (ticker_id);
CREATE INDEX ix_signals_generated_at ON signals (generated_at);
GO

CREATE TABLE signal_features
(
    feature_id BIGINT IDENTITY(1,1) NOT NULL,
    signal_id  INT          NOT NULL,
    [name]     NVARCHAR(50) NOT NULL,
    [value]    FLOAT        NOT NULL,
    CONSTRAINT pk_signal_features PRIMARY KEY (feature_id),
    CONSTRAINT fk_signal_features_signal_id FOREIGN KEY (signal_id) REFERENCES signals (signal_id),
    CONSTRAINT uq_signal_features_signal_id_name UNIQUE (signal_id, [name])
);
GO

CREATE TABLE signal_skip_reasons
(
    signal_id      INT NOT NULL,
    skip_reason_id INT NOT NULL,
    CONSTRAINT pk_signal_skip_reasons PRIMARY KEY (signal_id, skip_reason_id),
    CONSTRAINT fk_signal_skip_reasons_signal_id      FOREIGN KEY (signal_id)      REFERENCES signals (signal_id),
    CONSTRAINT fk_signal_skip_reasons_skip_reason_id FOREIGN KEY (skip_reason_id) REFERENCES skip_reasons (skip_reason_id)
);
GO

CREATE INDEX ix_signal_skip_reasons_skip_reason_id ON signal_skip_reasons (skip_reason_id);
GO

CREATE TABLE risk_decisions
(
    risk_decision_id  BIGINT IDENTITY(1,1) NOT NULL,
    signal_id         INT           NOT NULL,
    sizer             NVARCHAR(50)  NOT NULL,
    sized_quantity    INT           NOT NULL,
    equity            DECIMAL(19,4) NOT NULL,
    buying_power      DECIMAL(19,4) NOT NULL,
    trading_budget    DECIMAL(19,4) NOT NULL,
    account_exposure  DECIMAL(19,4) NOT NULL,
    strategy_exposure DECIMAL(19,4) NOT NULL,
    ticker_exposure   DECIMAL(19,4) NOT NULL,
    open_positions    INT           NOT NULL,
    shares_held       INT           NOT NULL,
    broker_shares     INT           NOT NULL,
    strategy_daily_pnl   DECIMAL(19,4) NOT NULL,
    strategy_drawdown    DECIMAL(19,4) NOT NULL,
    account_daily_change DECIMAL(19,4) NOT NULL,
    start_equity         DECIMAL(19,4) NOT NULL,
    CONSTRAINT pk_risk_decisions PRIMARY KEY (risk_decision_id),
    CONSTRAINT fk_risk_decisions_signal_id FOREIGN KEY (signal_id) REFERENCES signals (signal_id),
    CONSTRAINT uq_risk_decisions_signal_id UNIQUE (signal_id),
    CONSTRAINT ck_risk_decisions_sized_quantity CHECK (sized_quantity >= 0),
    CONSTRAINT ck_risk_decisions_strategy_drawdown CHECK (strategy_drawdown >= 0)
);
GO

-- proposed is NULL when the provider gave nothing usable (NaN in Python can't be stored).
CREATE TABLE risk_decision_parameters
(
    risk_decision_parameter_id BIGINT IDENTITY(1,1) NOT NULL,
    risk_decision_id           BIGINT       NOT NULL,
    [name]                     NVARCHAR(50) NOT NULL,
    [provider]                 NVARCHAR(50) NOT NULL,
    proposed                   FLOAT        NULL,
    used                       FLOAT        NOT NULL,
    clamped                    BIT          NOT NULL,
    rate_limited               BIT          NOT NULL,
    fell_back                  BIT          NOT NULL,
    CONSTRAINT pk_risk_decision_parameters PRIMARY KEY (risk_decision_parameter_id),
    CONSTRAINT fk_risk_decision_parameters_risk_decision_id FOREIGN KEY (risk_decision_id) REFERENCES risk_decisions (risk_decision_id),
    CONSTRAINT uq_risk_decision_parameters_risk_decision_id_name UNIQUE (risk_decision_id, [name]),

    CONSTRAINT ck_risk_decision_parameters_fell_back CHECK (
        fell_back = 0 OR (proposed IS NULL AND clamped = 0 AND rate_limited = 0)
    )
);
GO

-- One row per reviewed buy. check_price, check_price_at and price_move are all missing when there was no recent trade.
CREATE TABLE order_reviews
(
    order_review_id INT IDENTITY(1,1) NOT NULL,
    signal_id       INT            NOT NULL,
    signal_price    DECIMAL(19,4)  NOT NULL,
    check_price     DECIMAL(19,4)  NULL,
    check_price_at  DATETIME2      NULL,
    price_feed      NVARCHAR(10)   NOT NULL,
    price_move      DECIMAL(10,6)  NULL,
    max_price_move  DECIMAL(10,6)  NOT NULL,
    reviewed_at     DATETIME2      NOT NULL CONSTRAINT df_order_reviews_reviewed_at DEFAULT SYSUTCDATETIME(),
    CONSTRAINT pk_order_reviews_order_review_id PRIMARY KEY (order_review_id),
    CONSTRAINT fk_order_reviews_signal_id FOREIGN KEY (signal_id) REFERENCES signals (signal_id),
    CONSTRAINT uq_order_reviews_signal_id UNIQUE (signal_id),
    CONSTRAINT ck_order_reviews_signal_price CHECK (signal_price > 0),
    CONSTRAINT ck_order_reviews_max_price_move CHECK (max_price_move > 0),
    CONSTRAINT ck_order_reviews_check_price CHECK (check_price > 0),
    CONSTRAINT ck_order_reviews_price_feed CHECK (price_feed IN ('sip', 'iex')),
    CONSTRAINT ck_order_reviews_check_price_check_price_at_price_move CHECK (
        (check_price IS NOT NULL AND check_price_at IS NOT NULL AND price_move IS NOT NULL)
        OR
        (check_price IS NULL AND check_price_at IS NULL AND price_move IS NULL)
    )
);
GO

CREATE TABLE positions
(
    position_id     INT IDENTITY(1,1) NOT NULL,
    time_frame      NVARCHAR(10)  NOT NULL,
    holding_type    NVARCHAR(10)  NOT NULL,
    opened_at       DATETIME2     NOT NULL,
    closed_at       DATETIME2     NULL,
    [status]        NVARCHAR(25)  NOT NULL,
    entry_quantity  INT           NOT NULL,
    avg_entry_price DECIMAL(19,4) NOT NULL,
    realized_pnl    DECIMAL(19,4) NULL,
    max_gain        DECIMAL(19,4) NULL,
    max_loss        DECIMAL(19,4) NULL,
    exit_reason     NVARCHAR(50)  NULL,
    strategy_id     INT           NOT NULL,
    ticker_id       INT           NOT NULL,
    signal_id       INT           NULL,
    CONSTRAINT pk_positions PRIMARY KEY (position_id),
    CONSTRAINT fk_positions_strategy_id FOREIGN KEY (strategy_id) REFERENCES strategies (strategy_id),
    CONSTRAINT fk_positions_ticker_id   FOREIGN KEY (ticker_id)   REFERENCES tickers (ticker_id),
    CONSTRAINT fk_positions_signal_id   FOREIGN KEY (signal_id)   REFERENCES signals (signal_id),
    CONSTRAINT ck_positions_holding_type   CHECK (holding_type IN ('day', 'swing')),
    CONSTRAINT ck_positions_status         CHECK ([status] IN ('open', 'closed')),
    CONSTRAINT ck_positions_entry_quantity CHECK (entry_quantity > 0),
    CONSTRAINT ck_positions_exit_reason    CHECK (exit_reason IN
        ('signal', 'take_profit', 'stop_loss', 'end_of_day', 'kill_switch', 'manual', 'liquidation')),

    CONSTRAINT ck_positions_closed CHECK (
        ([status] = 'open'   AND closed_at IS NULL     AND exit_reason IS NULL) OR
        ([status] = 'closed' AND closed_at IS NOT NULL AND exit_reason IS NOT NULL)
    )
);
GO

CREATE UNIQUE INDEX uq_positions_signal_id ON positions (signal_id) WHERE signal_id IS NOT NULL;
CREATE INDEX ix_positions_strategy_id ON positions (strategy_id);
CREATE INDEX ix_positions_ticker_id ON positions (ticker_id);
CREATE INDEX ix_positions_opened_at ON positions (opened_at);
CREATE INDEX ix_positions_open ON positions (strategy_id, ticker_id) WHERE [status] = 'open';
GO

CREATE TABLE orders
(
    order_id           INT IDENTITY(1,1) NOT NULL,
    client_order_id    NVARCHAR(128) NOT NULL,
    alpaca_order_id    NVARCHAR(128) NULL,
    side               NVARCHAR(5)   NOT NULL,
    requested_quantity INT           NOT NULL,
    filled_quantity    INT           NOT NULL CONSTRAINT df_orders_filled_quantity DEFAULT 0,
    order_type         NVARCHAR(25)  NOT NULL,
    time_in_force      NVARCHAR(25)  NOT NULL,
    submitted_at       DATETIME2     NOT NULL,
    [status]           NVARCHAR(25)  NOT NULL,
    request_price      DECIMAL(19,4) NULL,
    filled_price       DECIMAL(19,4) NULL,
    reject_reason      NVARCHAR(256) NULL,
    strategy_id        INT           NOT NULL,
    ticker_id          INT           NOT NULL,
    signal_id          INT           NULL,
    position_id        INT           NULL,
    parent_order_id    INT           NULL,
    exit_reason        NVARCHAR(50)  NULL,
    CONSTRAINT pk_orders PRIMARY KEY (order_id),
    CONSTRAINT fk_orders_strategy_id     FOREIGN KEY (strategy_id)     REFERENCES strategies (strategy_id),
    CONSTRAINT fk_orders_ticker_id       FOREIGN KEY (ticker_id)       REFERENCES tickers (ticker_id),
    CONSTRAINT fk_orders_signal_id       FOREIGN KEY (signal_id)       REFERENCES signals (signal_id),
    CONSTRAINT fk_orders_position_id     FOREIGN KEY (position_id)     REFERENCES positions (position_id),
    CONSTRAINT fk_orders_parent_order_id FOREIGN KEY (parent_order_id) REFERENCES orders (order_id),
    CONSTRAINT uq_orders_client_order_id UNIQUE (client_order_id),
    CONSTRAINT ck_orders_side CHECK (side IN ('buy', 'sell')),
    CONSTRAINT ck_orders_requested_quantity CHECK (requested_quantity > 0),
    CONSTRAINT ck_orders_filled_quantity CHECK (filled_quantity >= 0 AND filled_quantity <= requested_quantity),
    CONSTRAINT ck_orders_exit_reason CHECK (exit_reason IN
        ('signal', 'take_profit', 'stop_loss', 'end_of_day', 'kill_switch', 'manual', 'liquidation')),
    CONSTRAINT ck_orders_exit_reason_sells_only CHECK (side = 'sell' OR exit_reason IS NULL)
);
GO

CREATE UNIQUE INDEX uq_orders_alpaca_order_id ON orders (alpaca_order_id) WHERE alpaca_order_id IS NOT NULL;
CREATE INDEX ix_orders_strategy_id ON orders (strategy_id);
CREATE INDEX ix_orders_ticker_id ON orders (ticker_id);
CREATE INDEX ix_orders_signal_id ON orders (signal_id);
CREATE INDEX ix_orders_position_id ON orders (position_id);
CREATE INDEX ix_orders_submitted_at ON orders (submitted_at);
CREATE INDEX ix_orders_parent_order_id ON orders (parent_order_id);
GO

CREATE TABLE trades
(
    trade_id          INT IDENTITY(1,1) NOT NULL,
    alpaca_fill_id    NVARCHAR(128) NULL,
    side              NVARCHAR(5)   NOT NULL,
    quantity          INT           NOT NULL,
    filled_at         DATETIME2     NOT NULL,
    fill_price        DECIMAL(19,4) NOT NULL,
    time_frame        NVARCHAR(10)  NOT NULL,
    exit_reason       NVARCHAR(50)  NULL,
    position_id       INT           NOT NULL,
    order_id          INT           NOT NULL,
    corrects_trade_id INT           NULL,
    CONSTRAINT pk_trades PRIMARY KEY (trade_id),
    CONSTRAINT fk_trades_position_id       FOREIGN KEY (position_id)       REFERENCES positions (position_id),
    CONSTRAINT fk_trades_order_id          FOREIGN KEY (order_id)          REFERENCES orders (order_id),
    CONSTRAINT fk_trades_corrects_trade_id FOREIGN KEY (corrects_trade_id) REFERENCES trades (trade_id),
    CONSTRAINT ck_trades_side     CHECK (side IN ('buy', 'sell')),
    CONSTRAINT ck_trades_quantity CHECK (quantity > 0),
    CONSTRAINT ck_trades_exit_reason CHECK (exit_reason IN
        ('signal', 'take_profit', 'stop_loss', 'end_of_day', 'kill_switch', 'manual', 'liquidation')),
    CONSTRAINT ck_trades_exit_reason_sells_only CHECK (side = 'sell' OR exit_reason IS NULL),

    CONSTRAINT ck_trades_fill_or_correction CHECK (alpaca_fill_id IS NOT NULL OR corrects_trade_id IS NOT NULL)
);
GO

CREATE UNIQUE INDEX uq_trades_alpaca_fill_id ON trades (alpaca_fill_id) WHERE alpaca_fill_id IS NOT NULL;
CREATE INDEX ix_trades_position_id ON trades (position_id);
CREATE INDEX ix_trades_order_id ON trades (order_id);
CREATE INDEX ix_trades_filled_at ON trades (filled_at);
GO

CREATE TABLE watchlist_history
(
    watchlist_history_id INT IDENTITY(1,1) NOT NULL,
    [date]               DATE         NOT NULL,
    [source]             NVARCHAR(50) NOT NULL,
    selected             BIT          NOT NULL,
    ticker_id            INT          NOT NULL,
    run_minute           SMALLINT     NOT NULL CONSTRAINT df_watchlist_history_run_minute DEFAULT 0,
    screener_version     NVARCHAR(20) NULL,
    CONSTRAINT pk_watchlist_history PRIMARY KEY (watchlist_history_id),
    CONSTRAINT fk_watchlist_history_ticker_id FOREIGN KEY (ticker_id) REFERENCES tickers (ticker_id),
    CONSTRAINT ck_watchlist_history_run_minute CHECK (run_minute >= 0),
    CONSTRAINT uq_watchlist_history_date_ticker_source_run UNIQUE ([date], ticker_id, [source], run_minute)
);
GO

CREATE INDEX ix_watchlist_history_ticker_id ON watchlist_history (ticker_id);
GO

CREATE TABLE data_health
(
    data_health_id       INT IDENTITY(1,1) NOT NULL,
    checked_at           DATETIME2    NOT NULL,
    time_frame           NVARCHAR(10) NOT NULL,
    missing_candles      INT          NOT NULL,
    stale_last_timestamp DATETIME2    NULL,
    zero_volume          INT          NOT NULL,
    duplicates           INT          NOT NULL,
    empty_values         INT          NOT NULL,
    lag_seconds          INT          NULL,
    market_data_plan     NVARCHAR(10) NOT NULL,
    [status]             NVARCHAR(25) NOT NULL,
    ticker_id            INT          NOT NULL,
    CONSTRAINT pk_data_health PRIMARY KEY (data_health_id),
    CONSTRAINT fk_data_health_ticker_id FOREIGN KEY (ticker_id) REFERENCES tickers (ticker_id),
    CONSTRAINT ck_data_health_status CHECK ([status] IN ('ok', 'warn', 'bad'))
);
GO

CREATE INDEX ix_data_health_ticker_id ON data_health (ticker_id);
CREATE INDEX ix_data_health_checked_at ON data_health (checked_at);
GO

CREATE TABLE bot_events
(
    bot_event_id INT IDENTITY(1,1) NOT NULL,
    event_type   NVARCHAR(50)  NOT NULL,
    occurred_at  DATETIME2     NOT NULL CONSTRAINT df_bot_events_occurred_at DEFAULT SYSUTCDATETIME(),
    details      NVARCHAR(MAX) NULL,
    strategy_id  INT           NULL,
    process      NVARCHAR(20)  NULL,
    git_commit   NVARCHAR(40)  NULL,
    CONSTRAINT pk_bot_events PRIMARY KEY (bot_event_id),
    CONSTRAINT fk_bot_events_strategy_id FOREIGN KEY (strategy_id) REFERENCES strategies (strategy_id),
    CONSTRAINT ck_bot_events_process CHECK (process IN ('bot', 'fill_stream', 'watchdog')),
    CONSTRAINT ck_bot_events_git_commit CHECK (LEN(git_commit) = 40 AND git_commit NOT LIKE '%[^0-9a-f]%')
);
GO

CREATE INDEX ix_bot_events_occurred_at ON bot_events (occurred_at);
CREATE INDEX ix_bot_events_strategy_id ON bot_events (strategy_id);
CREATE INDEX ix_bot_events_process_event_type ON bot_events (process, event_type);
GO

CREATE TABLE subscriptions
(
    subscription_id   INT IDENTITY(1,1) NOT NULL,
    [service_name]      NVARCHAR(50)  NOT NULL,
    [provider]        NVARCHAR(50)  NOT NULL,
    purpose           NVARCHAR(250) NULL,
    cost              DECIMAL(19,4) NOT NULL,
    billing_cycle     NVARCHAR(25)  NOT NULL,
    [start_date]        DATE          NOT NULL,
    end_date          DATE          NULL,
    is_active         BIT           NOT NULL CONSTRAINT df_subscriptions_is_active DEFAULT 1,
    payment_method_id INT           NOT NULL,
    CONSTRAINT pk_subscriptions PRIMARY KEY (subscription_id),
    CONSTRAINT fk_subscriptions_payment_method_id FOREIGN KEY (payment_method_id) REFERENCES payment_methods (payment_method_id)
);
GO

CREATE TABLE expenses
(
    expense_id        INT IDENTITY(1,1) NOT NULL,
    expense_name      NVARCHAR(50)  NOT NULL,
    [provider]        NVARCHAR(50)  NOT NULL,
    purpose           NVARCHAR(250) NULL,
    cost              DECIMAL(19,4) NOT NULL,
    purchase_date     DATE          NOT NULL,
    subscription_id   INT           NULL,
    payment_method_id INT           NOT NULL,
    CONSTRAINT pk_expenses PRIMARY KEY (expense_id),
    CONSTRAINT fk_expenses_subscription_id   FOREIGN KEY (subscription_id)   REFERENCES subscriptions (subscription_id),
    CONSTRAINT fk_expenses_payment_method_id FOREIGN KEY (payment_method_id) REFERENCES payment_methods (payment_method_id)
);
GO

CREATE INDEX ix_expenses_purchase_date ON expenses (purchase_date);
GO

CREATE TABLE broker_events
(
    broker_event_id BIGINT IDENTITY(1,1) NOT NULL,
    alpaca_order_id NVARCHAR(128) NULL,
    client_order_id NVARCHAR(128) NULL,
    execution_id    NVARCHAR(128) NULL,
    event_type      NVARCHAR(30)  NOT NULL,
    ticker          NVARCHAR(10)  NULL,
    event_at        DATETIME2     NULL,
    received_at     DATETIME2     NOT NULL CONSTRAINT df_broker_events_received_at DEFAULT SYSUTCDATETIME(),
    raw_json        NVARCHAR(MAX) NOT NULL,
    CONSTRAINT pk_broker_events PRIMARY KEY (broker_event_id)
);
GO

CREATE INDEX ix_broker_events_alpaca_order_id ON broker_events (alpaca_order_id);
CREATE INDEX ix_broker_events_execution_id ON broker_events (execution_id);
CREATE INDEX ix_broker_events_received_at ON broker_events (received_at);
GO

CREATE TABLE account_activities
(
    account_activity_id BIGINT IDENTITY(1,1) NOT NULL,
    alpaca_activity_id  NVARCHAR(128) NOT NULL,
    alpaca_order_id     NVARCHAR(128) NULL,
    activity_type       NVARCHAR(10)  NOT NULL,
    activity_at         DATETIME2     NOT NULL,
    ticker              NVARCHAR(10)  NULL,
    side                NVARCHAR(5)   NULL,
    quantity            DECIMAL(19,4) NULL,  -- not INT: a reverse split can leave fractional shares
    price               DECIMAL(19,4) NULL,
    net_amount          DECIMAL(19,4) NULL,
    loaded_at           DATETIME2     NOT NULL CONSTRAINT df_account_activities_loaded_at DEFAULT SYSUTCDATETIME(),
    raw_json            NVARCHAR(MAX) NOT NULL,
    CONSTRAINT pk_account_activities PRIMARY KEY (account_activity_id),

    CONSTRAINT uq_account_activities_alpaca_activity_id UNIQUE (alpaca_activity_id)
);
GO

CREATE INDEX ix_account_activities_alpaca_order_id ON account_activities (alpaca_order_id);
CREATE INDEX ix_account_activities_activity_at ON account_activities (activity_at);
GO

CREATE TABLE audit_log
(
    audit_id            INT IDENTITY(1,1) NOT NULL,
    audit_date          DATE          NOT NULL,
    audit_type          NVARCHAR(20)  NOT NULL,
    run_at              DATETIME2     NOT NULL CONSTRAINT df_audit_log_run_at DEFAULT SYSUTCDATETIME(),
    fills_at_alpaca     INT           NULL,
    fills_in_db         INT           NULL,
    missing_in_db       INT           NULL,
    missing_at_alpaca   INT           NULL,
    [status]            NVARCHAR(10)  NOT NULL,
    notes               NVARCHAR(MAX) NULL,
    resolved_at         DATETIME2     NULL,
    not_run_reason      NVARCHAR(250) NULL,
    catch_up_fills      INT           NULL,
    audit_fills         INT           NULL,
    price_mismatches    INT           NULL,
    quantity_mismatches INT           NULL,
    share_mismatches    INT           NULL,
    alpaca_cash         DECIMAL(19,4) NULL,
    expected_cash       DECIMAL(19,4) NULL,
    CONSTRAINT pk_audit_log PRIMARY KEY (audit_id),
    CONSTRAINT ck_audit_log_audit_type CHECK (audit_type IN ('end_of_day', 'catch_up')),
    CONSTRAINT ck_audit_log_status CHECK ([status] IN ('pass', 'fail', 'not_run')),
    CONSTRAINT ck_audit_log_not_run CHECK (
        ([status] = 'not_run' AND not_run_reason IS NOT NULL
            AND fills_at_alpaca IS NULL AND fills_in_db IS NULL AND missing_in_db IS NULL
            AND missing_at_alpaca IS NULL AND catch_up_fills IS NULL AND audit_fills IS NULL
            AND price_mismatches IS NULL AND quantity_mismatches IS NULL AND share_mismatches IS NULL
            AND alpaca_cash IS NULL)
        OR
        ([status] <> 'not_run' AND not_run_reason IS NULL
            AND fills_at_alpaca IS NOT NULL AND fills_in_db IS NOT NULL AND missing_in_db IS NOT NULL
            AND missing_at_alpaca IS NOT NULL AND catch_up_fills IS NOT NULL AND audit_fills IS NOT NULL
            AND price_mismatches IS NOT NULL AND quantity_mismatches IS NOT NULL)
    ),
    CONSTRAINT ck_audit_log_cash CHECK (
        (alpaca_cash IS NULL AND expected_cash IS NULL) OR (alpaca_cash IS NOT NULL AND expected_cash IS NOT NULL)
    ),
    CONSTRAINT ck_audit_log_resolved CHECK (resolved_at IS NULL OR [status] = 'fail')
);
GO

CREATE INDEX ix_audit_log_audit_date ON audit_log (audit_date);
GO

CREATE TABLE audit_failures
(
    audit_failure_id INT IDENTITY(1,1) NOT NULL,
    audit_id         INT           NOT NULL,
    kind             NVARCHAR(30)  NOT NULL,
    ticker           NVARCHAR(10)  NULL,
    alpaca_fill_id   NVARCHAR(128) NULL,
    details          NVARCHAR(MAX) NULL,
    CONSTRAINT pk_audit_failures PRIMARY KEY (audit_failure_id),
    CONSTRAINT fk_audit_failures_audit_id FOREIGN KEY (audit_id) REFERENCES audit_log (audit_id),
    CONSTRAINT ck_audit_failures_kind CHECK (kind IN ('missing_in_db', 'missing_at_alpaca', 'price_mismatch',
        'quantity_mismatch', 'order_fill_mismatch', 'share_mismatch', 'cash', 'unreadable_activity',
        'untracked_symbol', 'eod_position_open')),
    CONSTRAINT ck_audit_failures_ticker CHECK (
        (kind IN ('cash', 'unreadable_activity', 'untracked_symbol') AND ticker IS NULL)
        OR (kind NOT IN ('cash', 'unreadable_activity', 'untracked_symbol') AND ticker IS NOT NULL)
    )
);
GO

CREATE INDEX ix_audit_failures_audit_id ON audit_failures (audit_id);
CREATE INDEX ix_audit_failures_ticker ON audit_failures (ticker);
GO

CREATE TABLE cash_adjustments
(
    cash_adjustment_id INT IDENTITY(1,1) NOT NULL,
    amount             DECIMAL(19,4) NOT NULL,
    effective_date     DATE          NOT NULL,
    reason             NVARCHAR(30)  NOT NULL,
    note               NVARCHAR(250) NULL,
    created_at         DATETIME2     NOT NULL CONSTRAINT df_cash_adjustments_created_at DEFAULT SYSUTCDATETIME(),
    CONSTRAINT pk_cash_adjustments PRIMARY KEY (cash_adjustment_id),
    CONSTRAINT ck_cash_adjustments_amount CHECK (amount <> 0),
    CONSTRAINT ck_cash_adjustments_reason CHECK (reason IN ('deposit', 'withdrawal', 'fee', 'dividend', 'interest',
        'correction', 'other'))
);
GO

CREATE TABLE health_status
(
    health_status_id     INT IDENTITY(1,1) NOT NULL,
    recorded_at          DATETIME2    NOT NULL CONSTRAINT df_health_status_recorded_at DEFAULT SYSUTCDATETIME(),
    cpu_pct              DECIMAL(5,2) NULL,
    memory_pct           DECIMAL(5,2) NULL,
    disk_pct             DECIMAL(5,2) NULL,
    cycle_seconds        DECIMAL(7,2) NULL,
    tickers_checked      INT          NULL,
    tickers_bad          INT          NULL,
    api_calls            INT          NOT NULL,
    rate_limit_remaining INT          NULL,
    errors               INT          NOT NULL,
    db_used_mb           INT          NULL,
    db_max_mb            INT          NULL,
    process              NVARCHAR(20) NOT NULL,
    CONSTRAINT pk_health_status PRIMARY KEY (health_status_id),
    CONSTRAINT ck_health_status_process CHECK (process IN ('bot', 'fill_stream'))
);
GO

CREATE INDEX ix_health_status_recorded_at ON health_status (recorded_at);
CREATE INDEX ix_health_status_process_recorded_at ON health_status (process, recorded_at);
GO

-- The long-term archive of health_status: raw rows are deleted after the rollup, so this is the only copy.
CREATE TABLE health_status_hourly
(
    health_status_hourly_id  INT IDENTITY(1,1) NOT NULL,
    process                  NVARCHAR(20) NOT NULL,
    hour_start               DATETIME2(0) NOT NULL,
    beats                    INT          NOT NULL,
    cycles                   INT          NOT NULL,
    cpu_pct_min              DECIMAL(5,2) NULL,
    cpu_pct_avg              DECIMAL(5,2) NULL,
    cpu_pct_max              DECIMAL(5,2) NULL,
    memory_pct_min           DECIMAL(5,2) NULL,
    memory_pct_avg           DECIMAL(5,2) NULL,
    memory_pct_max           DECIMAL(5,2) NULL,
    disk_pct_min             DECIMAL(5,2) NULL,
    disk_pct_avg             DECIMAL(5,2) NULL,
    disk_pct_max             DECIMAL(5,2) NULL,
    cycle_seconds_min        DECIMAL(7,2) NULL,
    cycle_seconds_avg        DECIMAL(7,2) NULL,
    cycle_seconds_max        DECIMAL(7,2) NULL,
    api_calls_max            INT          NOT NULL,
    rate_limit_remaining_min INT          NULL,
    errors                   INT          NOT NULL,
    db_used_mb_max           INT          NULL,
    db_max_mb                INT          NULL,
    rolled_up_at             DATETIME2    NOT NULL CONSTRAINT df_health_status_hourly_rolled_up_at DEFAULT SYSUTCDATETIME(),
    CONSTRAINT pk_health_status_hourly PRIMARY KEY (health_status_hourly_id),
    CONSTRAINT uq_health_status_hourly_process_hour UNIQUE (process, hour_start),
    CONSTRAINT ck_health_status_hourly_process CHECK (process IN ('bot', 'fill_stream')),
    CONSTRAINT ck_health_status_hourly_hour_start CHECK (DATEPART(minute, hour_start) = 0
                                                         AND DATEPART(second, hour_start) = 0),
    CONSTRAINT ck_health_status_hourly_beats CHECK (beats > 0),
    CONSTRAINT ck_health_status_hourly_cycles CHECK (cycles BETWEEN 0 AND beats)
);
GO

-- 'swing' so the end-of-day job never closes a position the bot didn't open.
INSERT INTO strategies (strategy, time_frame, default_holding_type, budget, mode)
VALUES
    ('manual',  'none', 'swing', 0, 'off'),
    ('unknown', 'none', 'swing', 0, 'off');
GO

-- Steps of 10 so later codes (E2's checks, the ML model) fit between without renumbering.
INSERT INTO skip_reasons (skip_reason_id, code, [description], [priority])
VALUES
    (1,  'shadow',                   'Strategy is in shadow mode',                  10),
    (2,  'strategy_off',             'Strategy is switched off',                    20),
    (3,  'kill_switch',              'Account lost too much today',                 30),
    (4,  'audit_mismatch',           'Database and Alpaca disagree',                40),
    (5,  'drawdown_limit',           'Strategy fell too far from its peak',         50),
    (6,  'daily_halt',               'Strategy hit today''s limit',                 60),
    (7,  'max_leverage',             'Would need borrowed money',                   70),
    (8,  'buying_power',             'More than Alpaca''s buying power',            80),
    (9,  'budget_exhausted',         'No room left in the strategy''s budget',      90),
    (10, 'max_positions',            'Account holds the maximum positions',         100),
    (11, 'max_per_ticker',           'Too much money in one ticker',                110),
    (12, 'max_positions_per_ticker', 'Strategy can''t stack more of this ticker',   120),
    (13, 'cooldown',                 'Still waiting after the last exit',           130),
    (14, 'zero_quantity',            'One share costs more than the slice',         140),
    (15, 'max_order_size',           'Single order too large (likely a bug)',       150),
    (16, 'nothing_to_sell',          'Sell with no shares held',                    500),
    (17, 'invalid_exit_prices',      'Stop or target on the wrong side of the price', 160),
    (18, 'market_closed',            'Market is closed',                            170),
    (19, 'too_late_to_buy',          'Too close to the close for a new buy',        180),
    (20, 'not_tradable',             'Alpaca can''t trade this ticker',             190),
    (21, 'open_order',               'An order for this is already out',            200),
    (22, 'stale_price',              'No recent trade to check the price against',  210),
    (23, 'price_moved',              'Price moved too far since the signal',        220),
    (24, 'audit_failure',            'An audit found this ticker''s records wrong', 45),
    (25, 'database_write_failed',    'A database save is failing',                  35),
    (26, 'entry_model',              'The entry model rejected this buy',           15);
GO

CREATE TRIGGER trg_strategies_budget_set_at ON strategies
AFTER UPDATE
AS
BEGIN
    SET NOCOUNT ON;
    IF NOT UPDATE(budget) RETURN;

    UPDATE s
    SET budget_set_at = SYSUTCDATETIME()
    FROM strategies s
    JOIN inserted i ON i.strategy_id = s.strategy_id
    JOIN deleted d ON d.strategy_id = i.strategy_id
    WHERE i.budget <> d.budget;

    INSERT INTO bot_events (event_type, details, strategy_id)
    SELECT 'budget_changed', CONCAT('Budget changed from ', d.budget, ' to ', i.budget), i.strategy_id
    FROM inserted i
    JOIN deleted d ON d.strategy_id = i.strategy_id
    WHERE i.budget <> d.budget;
END;
GO
