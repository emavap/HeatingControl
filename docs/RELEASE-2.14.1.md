# Heating Control 2.14.1

**A phone that falls silent keeps its last answer for two hours.** Until now a person or
tracker that became `unknown` or `unavailable` while Home Assistant was running counted as
away at once. Its last answer, home or away, now counts for two hours and then the phone
counts as away, as before.

- The two hours start at the last answer and go on over a restart. It is the same rule as
  the one after a restart in 2.14.0, not a second one on top.
- A new answer counts at the next update. Every phone is counted by itself.
- When the two hours end, the phone counts as away, also if Home Assistant was restarted
  during the silence. 2.14.0 assumed somebody was home in that case.
- Not changed: a phone that never gave an answer, and the start after Home Assistant was
  off for more than two hours.
- A schedule with its own trackers, all of them silent for more than two hours, follows the
  presence of the whole house, as before.
- The list of missing information names the silent phone, its last answer and until when
  that counts. There is no new setting and no notification.

With phones that report normally nothing changes. 2.14.0 can be installed again; it reads
the stored answers of this version.
