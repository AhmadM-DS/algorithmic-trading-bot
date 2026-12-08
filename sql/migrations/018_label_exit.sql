SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

ALTER TABLE signals ADD
    label_exit NVARCHAR(20) NULL
        CONSTRAINT ck_signals_label_exit CHECK (label_exit IN ('stop_loss', 'take_profit', 'end_of_day'));
GO

ALTER TABLE signals ADD CONSTRAINT ck_signals_label_exit_needs_label CHECK (label_exit IS NULL OR label_pnl IS NOT NULL);
GO

GRANT UPDATE ON dbo.signals (label_exit) TO bot_role;
GRANT SELECT ON dbo.signals (label_exit) TO claude_reader_role;
GO
