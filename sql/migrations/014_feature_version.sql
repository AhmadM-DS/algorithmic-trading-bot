SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- ML-3 / ML-4: which version of the shared feature builder made a signal's features. NULL on rows saved before it.
ALTER TABLE signals ADD feature_version NVARCHAR(20) NULL;
GO

-- Features are decision-time snapshots: never changed or deleted.
DENY UPDATE, DELETE ON dbo.signal_features TO bot_role;

GRANT SELECT ON dbo.signals (feature_version) TO claude_reader_role;
GO
