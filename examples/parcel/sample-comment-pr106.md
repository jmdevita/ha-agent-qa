<!-- ha-agent-qa:parcelapp -->
## 🤖 Agent QA (advisory)

<sub>`qwen4-35b-gufo` · commit `5310213` · HA 2026.12.0 · 12 steps</sub>

The new date parser works as claimed on the sensor side: ambiguous carrier dates are settled by a day-over-12 event or the recency rule, frozen parcels skip the recency rule and get date_guessed, timezones in carrier text are ignored with the time kept as written, and old event dates are no longer empty. The card shows guessed dates as the carrier's raw text and handles the empty case cleanly. However, expected delivery dates are mishandled on the card: Today/Tomorrow/Yesterday labels and window times are computed from the UTC date/time of date_expected rather than HA's local time, so a parcel expected today is labelled "Today" with a UTC clock time and a parcel expected tomorrow is also labelled "Today", and a cross-day window renders as "Today, 15:43 – 15:43". These two failures should hold up the merge.

**Verdict:** ❌ 2 behaviours failed · 8 passed · 5 could not be tested · harness checks 4/4

<details><summary><b>Harness checks</b> 4/4</summary>

| Check | Result | Detail |
|---|---|---|
| Home Assistant cannot reach hosts outside the allowlist. | ✅ pass |  |
| The integration logged no errors during the run. | ✅ pass |  |
| No token, password or declared secret appears in the Home Assistant log. | ✅ pass |  |
| No parcel sensor is unavailable at the end of the run. | ✅ pass |  |

</details>

<details><summary><b>✅ Passed (8)</b></summary>

| # | Behaviour | Setup | Expected | Observed | Screenshot |
|---|---|---|---|---|---|
| 1 | Ambiguous event date settled by another event with day over 12 | HA tz Australia/Sydney, 5 Dec 2026 ~16:43 local; profile en-AU DMY 24h | Parcel with events '04.12.2026 10:00' and '15.12.2026 09:00' (day-first proven by 15): normalized dates 2026-12-04T10:00:00 and 2026-12-15T09:00:00, date_guessed false for both; event_date sensor 2026-12-15. | Normalized sensor: '04.12.2026 10:00' → 2026-12-04T10:00:00, '15.12.2026 09:00' → 2026-12-15T09:00:00, both date_guessed false. Card shows 'Dec 4, 10:00' for the latest event. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 2 | Ambiguous latest event date settled by recency rule (one reading within last two weeks) | HA tz Australia/Sydney, 5 Dec 2026; en-AU DMY 24h | Parcel with only event '04.12.2026 08:00' on 5 Dec 2026: 4 Dec is within last two weeks, 12 Apr is not, so date is 2026-12-04T08:00:00, date_guessed false. | Parcel AMB-RECENT with only '04.12.2026 08:00': normalized date 2026-12-04T08:00:00, date_guessed false (4 Dec within last two weeks, 12 Apr not). Card shows 'Dec 4, 08:00'. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 3 | Ambiguous date with nothing settling it is a guess | HA tz Australia/Sydney, 5 Dec 2026; en-AU DMY 24h | Parcel with only event '04.06.2026 08:00' on 5 Dec 2026: both readings far from now; normalized date is the reading closest to now (2026-06-04T08:00:00), date_guessed true, and the card shows the carrier's text '04.06.2026 08:00' instead of a formatted date. | Parcel AMB-GUESS with only '04.06.2026 08:00': normalized date 2026-06-04T08:00:00 (closest to now), date_guessed true. Card shows the carrier's text '04.06.2026 08:00' instead of a formatted date. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 4 | Frozen parcel skips the recency rule | HA tz Australia/Sydney, 5 Dec 2026; en-AU DMY 24h | Frozen (status_code 1) parcel with only event '03.12.2026 08:00' on 5 Dec 2026: recency rule skipped, so date is guessed (closest reading) with date_guessed true; a non-frozen parcel with the same event gets 2026-12-03T08:00:00 with date_guessed false. | Frozen parcel AMB-FROZEN (status 1) with '03.12.2026 08:00': date 2026-12-03T08:00:00 but date_guessed true (recency rule skipped, card shows carrier text '03.12.2026 08:00'). Non-frozen AMB-NOTFROZEN with same event: 2026-12-03T08:00:00, date_guessed false, card shows 'Dec 3, 08:00'. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 5 | Same-day event from a timezone ahead is read as that day, not month-first | HA tz Australia/Sydney, 5 Dec 2026 ~16:43 local; en-AU DMY 24h | Event '05.12.2026 23:30' on the morning of 5 Dec 2026 with no other settling event: read as 2026-12-05T23:30:00 (day-first), date_guessed false. | Event '05.12.2026 23:30 GMT+8' on the morning of 5 Dec (Sydney): normalized 2026-12-05T23:30:00, date_guessed false — read as 5 Dec, not 12 May. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 6 | Timezone in carrier text ignored, time kept as written, no offset in normalized date | HA tz Australia/Sydney; en-AU DMY 24h | Event '04.12.2026 23:30 GMT+8' normalizes to 2026-12-04T23:30:00 with no offset; date_raw keeps the original string. | '05.12.2026 23:30 GMT+8' normalized to 2026-12-05T23:30:00 — no offset, time kept as written, GMT+8 not flipped to -08:00; date_raw keeps the original string. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 7 | event_date no longer empty for events more than a week old | HA tz Australia/Sydney, 5 Dec 2026; en-AU DMY 24h | Parcel whose latest event is e.g. 2026-11-20 (two weeks old): event_date attribute is 2026-11-20, not empty/Unknown. | Parcel OLD-EVENT with latest event '20.11.2026 14:00' (15 days old): normalized date 2026-11-20T14:00:00, date_guessed false; card shows 'Nov 20, 14:00'. event_date not empty. | [`01-event-dates-en-AU-DMY-24h.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/102) |
| 8 | No parcels at all | empty scenario, HA tz Australia/Sydney, en-AU DMY 24h | Card shows an empty/no-parcels message without console errors; sensors report 0 parcels / empty lists. | With the empty scenario (0 deliveries), both card variants show 'Parcels / 0 active / No parcels on the way.' with no console errors. | [`03-no-parcels.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/103) |


</details>

<details><summary><b>❓ Could not test (5)</b></summary>

| # | Behaviour | Why |
|---|---|---|
| 1 | Card event date and expected times in en-US MDY 12h and YMD profiles (B11) | Step limit reached before switching profiles; only en-AU DMY 24h was tested. |
| 2 | Guessed event date showing carrier text in en-US and YMD profiles (B12) | Step limit reached; carrier-text fallback was only verified in the en-AU profile. |
| 3 | event_date sensor attribute for old events (B7 sensor side) | Only the normalized sensor and card were checked for the old-event parcel; the recent/active shipment sensors were not re-read for that parcel. |
| 4 | Card event date and expected times follow profile date order and 12/24-hour setting | Planned, but no result was recorded |
| 5 | Guessed event date shows carrier text on card in all profiles | Planned, but no result was recorded |


</details>

<details open><summary><b>❌ Failed (2)</b></summary>

| # | Behaviour | Setup | Expected | Observed | Repro | Screenshot |
|---|---|---|---|---|---|---|
| 1 | Card shows expected dates Today/Tomorrow/Yesterday | HA tz Australia/Sydney, 5 Dec 2026 ~16:43 local; profile en-AU DMY 24h | Parcels with date_expected today, tomorrow, yesterday in HA's zone show 'Today', 'Tomorrow', 'Yesterday' on the card. | Card shows 'Today, 01:43' for a parcel expected today, but 'Today, 15:43' for a parcel expected tomorrow, and 'Dec 4, 15:43' (no 'Yesterday') for a parcel expected yesterday. The day label is computed from the UTC date of date_expected, not HA's local date: date_expected 2026-12-06T01:43:38Z is 6 Dec 12:43 in Sydney (today) but labelled 'Today' from the UTC day 6 Dec, while 2026-12-06T15:43:38Z is 7 Dec 02:43 in Sydney (tomorrow) yet labelled 'Today'. | `HA tz Australia/Sydney, local time 5 Dec ~16:43. Parcel EXP-TODAY date_expected 2026-12-06T01:43:38Z → card 'Today, 01:43' (should be Tomorrow); EXP-TOMORROW date_expected 2026-12-06T15:43:38Z → 'Today, 15:43' (should be Tomorrow); EXP-YESTERDAY date_expected 2026-12-04T15:43:38Z → 'Dec 4, 15:43' (should be Yesterday).` | [`02-expected-dates-en-AU.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/101) |
| 2 | Expected delivery window (date_expected + date_expected_end) | HA tz Australia/Sydney, 5 Dec 2026 ~16:43 local; en-AU DMY 24h | Parcel with date_expected and date_expected_end shows a window on the card (e.g. 'Expected 5 Dec, 10:00 - 12:00' style) and sensor date_expected_end is the end day. | Window across days (date_expected 2026-12-06T15:43:38Z, end 2026-12-07T15:43:38Z) shows 'Today, 15:43 – 15:43': the end day is dropped and the start time repeated, so the window is meaningless. Same-day window (2026-12-05T23:43:38Z – 2026-12-06T01:43:38Z) shows 'Yesterday, 23:43 – 01:43' — times as written in UTC, day label from UTC date. | `Parcel WINDOW-CROSS: date_expected 2026-12-06T15:43:38Z, date_expected_end 2026-12-07T15:43:38Z, HA tz Australia/Sydney → card 'Today, 15:43 – 15:43'.` | [`02-expected-dates-en-AU.png`](https://github.com/OWNER/REPO/actions/runs/1/artifacts/101) |


</details>

<details><summary><b>🔎 Other findings (3)</b></summary>

- **Expected-day labels use UTC, not HA's timezone.** In en-AU/Sydney on 5 Dec ~16:43 local, date_expected 2026-12-06T01:43:38Z (6 Dec 12:43 Sydney = today) shows 'Today, 01:43' and 2026-12-06T15:43:38Z (7 Dec Sydney = tomorrow) also shows 'Today, 15:43'; a parcel expected yesterday shows 'Dec 4, 15:43' instead of 'Yesterday'. The change claims 'Now is HA's configured timezone' but the card's expected-day logic still uses the UTC date and prints the UTC clock time. Repro: `HA tz Australia/Sydney; parcel with date_expected 2026-12-06T01:43:38Z → card 'Today, 01:43' (screenshot 02-expected-dates-en-AU.png).`
- **Cross-day delivery window renders as a meaningless repeat.** date_expected 2026-12-06T15:43:38Z with date_expected_end 2026-12-07T15:43:38Z shows 'Today, 15:43 – 15:43': the end day is dropped and the start time repeated. A same-day window shows 'Yesterday, 23:43 – 01:43' with UTC times. Repro: `Parcel WINDOW-CROSS in screenshot 02-expected-dates-en-AU.png.`
- **Frozen parcel with no expected date shows 'No recent updates' as its ETA line.** The frozen parcel (status 1, no date_expected) shows 'No recent updates' where other parcels show a time; arguably fine, but it reads like a raw placeholder next to the formatted rows. Repro: `Screenshot 01-event-dates-en-AU-DMY-24h.png, AMB-FROZEN row.`


</details>

<sub>Written by a model driving a throwaway Home Assistant; check anything failed or not tested before acting on it. Screenshots and the full transcript: [the run's artifact](https://github.com/OWNER/REPO/actions/runs/1/artifacts/100) · [workflow run](https://github.com/OWNER/REPO/actions/runs/1).</sub>
