SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

ALTER TABLE watchlist_history ADD
    run_minute       SMALLINT     NOT NULL
        CONSTRAINT df_watchlist_history_run_minute DEFAULT 0
        CONSTRAINT ck_watchlist_history_run_minute CHECK (run_minute >= 0),
    screener_version NVARCHAR(20) NULL;
GO

ALTER TABLE watchlist_history DROP CONSTRAINT uq_watchlist_history_date_ticker_source;
GO

ALTER TABLE watchlist_history ADD CONSTRAINT uq_watchlist_history_date_ticker_source_run
    UNIQUE ([date], ticker_id, [source], run_minute);
GO

GRANT SELECT ON dbo.watchlist_history (run_minute, screener_version) TO claude_reader_role;
GO
