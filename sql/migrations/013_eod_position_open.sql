SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- AUD-17: a position of a holding type closed at the end of the day, still open after the close.
-- It has a ticker, so ck_audit_failures_ticker needs no change.
ALTER TABLE audit_failures DROP CONSTRAINT ck_audit_failures_kind;
GO

ALTER TABLE audit_failures ADD CONSTRAINT ck_audit_failures_kind CHECK (kind IN ('missing_in_db', 'missing_at_alpaca',
    'price_mismatch', 'quantity_mismatch', 'order_fill_mismatch', 'share_mismatch', 'cash', 'unreadable_activity',
    'untracked_symbol', 'eod_position_open'));
GO
