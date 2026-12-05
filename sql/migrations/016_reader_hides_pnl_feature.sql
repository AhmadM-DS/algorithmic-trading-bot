SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- strategy_pnl_today is a strategy's realized P/L today over its budget, so
-- claude_reader_role never sees its rows, like risk_decisions.strategy_daily_pnl and strategies.budget. Every other
-- feature stays readable, and the bot and the admin see every row.
CREATE FUNCTION dbo.fn_reader_feature_filter (@name NVARCHAR(50))
RETURNS TABLE
WITH SCHEMABINDING
AS
RETURN SELECT 1 AS visible
WHERE @name <> N'strategy_pnl_today' OR IS_ROLEMEMBER(N'claude_reader_role') = 0;
GO

CREATE SECURITY POLICY dbo.reader_feature_filter
ADD FILTER PREDICATE dbo.fn_reader_feature_filter([name]) ON dbo.signal_features
WITH (STATE = ON);
GO
