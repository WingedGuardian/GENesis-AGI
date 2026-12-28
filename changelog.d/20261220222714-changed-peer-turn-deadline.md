- **A peer request now knows its deadline and is told to wrap up before it.** When
  another agent sends Genesis a request, the session that answers it is told when it
  must finish and when to stop gathering, and a research request gets a budget (at
  most 8 helpers at once, about 15 web calls each). For requests from your own agents,
  that session also runs with at most 8 helpers at once, no nested helpers, no
  Workflow tool and at most 120 web searches, and is
  reminded to write its answer once the wrap-up time passes and again at 10 and 5
  minutes left. Long research requests that used to be cut off at their limit with
  nothing to show now have time set aside to write up. The web-research skill carries
  the same budget.
