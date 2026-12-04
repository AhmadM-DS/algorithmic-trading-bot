SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- ML-1 / STR-8: a buy the entry slot's model rejects. Right after shadow: a shadow buy is never sent anyway.
INSERT INTO skip_reasons (skip_reason_id, code, [description], [priority])
VALUES (26, 'entry_model', 'The entry model rejected this buy', 15);
GO

-- ML-6: which version of the shadow labeler worked out label_pnl (NULL until a row is labeled), and why a shadow buy
-- won't get a label (skipped: it can't be simulated; given_up: no label within LABEL_RETRY_DAYS). A signal is labeled,
-- skipped or given up, never two of them.
ALTER TABLE signals ADD
    label_version NVARCHAR(20) NULL,
    label_status  NVARCHAR(20) NULL CONSTRAINT ck_signals_label_status CHECK (label_status IN ('skipped', 'given_up'));
GO

ALTER TABLE signals ADD CONSTRAINT ck_signals_label_or_status CHECK (label_pnl IS NULL OR label_status IS NULL);
GO

GRANT SELECT ON dbo.signals (label_version, label_status) TO claude_reader_role;
GO

-- A saved signal is a decision record: the bot may only write its simulated label or why it has none, once.
REVOKE UPDATE ON dbo.signals FROM bot_role;
GRANT UPDATE ON dbo.signals (label_pnl, label_source, label_version, label_status) TO bot_role;
GO
