SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

ALTER TABLE bot_events ADD
    process    NVARCHAR(20) NULL
        CONSTRAINT ck_bot_events_process CHECK (process IN ('bot', 'fill_stream', 'watchdog')),
    git_commit NVARCHAR(40) NULL
        CONSTRAINT ck_bot_events_git_commit CHECK (LEN(git_commit) = 40 AND git_commit NOT LIKE '%[^0-9a-f]%');
GO

CREATE INDEX ix_bot_events_process_event_type ON bot_events (process, event_type);
GO

GRANT SELECT ON dbo.bot_events (process, git_commit) TO claude_reader_role;
GO
