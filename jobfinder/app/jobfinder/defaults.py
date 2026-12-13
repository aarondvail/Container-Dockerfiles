"""Default settings. Every key here can be changed on the Settings page; values are kept in the `settings` table."""

DEFAULT_SETTINGS = {
    "criteria": {
        "queries": [
            "devsecops", "devops engineer", "platform engineer", "site reliability engineer",
            "release engineer", "cloud engineer", "devops manager", "devsecops manager", "IT manager",
        ],
        "sources": {"himalayas": True, "linkedin": True, "indeed": False, "dice": True},   # Indeed: by email only
        "excludeWords": ["account executive", "account manager", "sales", "react native",
                         "ios engineer", "android", "marketing"],
        "excludeCompanies": [],
        "types": ["Full Time", "Contractor"],
        "country": "US",
        "maxAgeDays": 7,          # phrase searches only look at postings this recent
        "remoteOnly": True,       # phrase searches ask the sites for remote roles
    },
    "schedule": {
        "cron": "31 7,12,18 * * *",   # job sites (minute hour day month weekday)
        "emailCron": "47 7,12,18 * * *",   # Gmail: job-alert emails and replies (kept apart to spare Gmail's quota)
        "timezone": "",                 # blank: server time zone (TIMEZONE in the env file)
    },
    "limits": {
        "linkedinDetailFetches": 40,   # job pages opened per run for descriptions and status
        "linkedinSpacingSeconds": 1.5,
        "postingChecks": 40,           # stored postings re-checked per run for removed/paused
        "detailFetchesPerSite": 15,    # Indeed and Dice job pages opened per run for descriptions
        "descriptionChars": 7000,
    },
    "gmail": {
        "enabled": True,
        "lastScanAt": None,
        "lastAlertScanAt": None,
        "alertSenders": {
            "linkedin": ["jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com"],
            "indeed": ["donotreply@jobalert.indeed.com", "alert@indeed.com"],
            "dice": ["dice@connect.dice.com", "jobalerts@dice.com"],
        },
        "replyExcludeSenders": ["newsletters-noreply@linkedin.com", "indeedapply@indeed.com"],
        "atsDomains": ["myworkday.com", "greenhouse", "lever.co", "icims", "dayforce", "ultipro",
                       "smartrecruiters", "jobvite", "taleo", "ashby", "njoyn", "workable", "bamboohr"],
        "useAI": False,           # sort recruiter mail with the AI from ai.py (Ollama via OLLAMA_URL, or Anthropic)
    },
    "ai": {
        "writing": "",            # Ollama model for résumés, cover letters, answers ("" = OLLAMA_MODEL_WRITING / OLLAMA_MODEL)
        "sorting": "",            # Ollama model for sorting email ("" = OLLAMA_MODEL_SORTING / OLLAMA_MODEL)
        "k8s": False,             # Run on Kubernetes: spread requests over the nodes below (off = OLLAMA_URL only)
        "nodes": [],              # Ollama node addresses (or OLLAMA_NODES in JobFinder.env)
        "fallback": True,         # with no node answering, use OLLAMA_URL
    },
    "telegram": {
        "enabled": False,
        "botToken": "",           # or set TELEGRAM_BOT_TOKEN in .env (the environment wins)
        "chatIds": [],            # numbers or @channel names
        "parseMode": "HTML",
        "disablePreview": True,
        "silent": False,          # deliver without sound
        "events": {
            "followupNew": True,       # new interview, recruiter or info follow-up
            "followupOverdue": True,   # an open follow-up just passed its due date
            "watchedCompany": True,    # new roles at a watched company
            "newJobsDigest": False,    # a list of every new role after each run
            "loginNeeded": True,       # a site session expired or showed a check
            "runProblems": False,      # a run hit errors
            "rejections": False,
        },
        "digest": {"minPay": 0, "maxListed": 15, "remoteOnly": False},
        "quietHours": {"enabled": False, "start": "22:00", "end": "07:00", "mode": "defer"},  # defer | silent
        "commandsEnabled": True,  # /status /scan /followups /jobs /mute /unmute /help from allowed chats
        "updateOffset": 0,
        "mutedUntil": None,
    },
}
