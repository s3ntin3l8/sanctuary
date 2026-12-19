## Visual check

32 shots (8 scenes) compared: **16 changed** in 6 scene(s), 0 new, 0 removed, 16 identical.

| Scene | Result | Where and what |
| --- | --- | --- |
| `case-calendar` | changed 4 of 4 | desktop: 18017–51709 px, area 1385×715 at 41,185 (76.4% of the shot), in `list in complementary "Case brief"`<br>phone: 856–879 px, area 329×273 at 41,439 (27.3% of the shot), in `list "Months" (ol.flex)` |
| `case-costs` | changed 2 of 4 | desktop: 16373–50092 px, area 1385×686 at 41,214 (73.3% of the shot), in `list in complementary "Case brief"` |
| `case-graph` | changed 2 of 4 | desktop: 16373–50092 px, area 1385×686 at 41,214 (73.3% of the shot), in `list in complementary "Case brief"` |
| `case-review` | changed 2 of 4 | desktop: 16373–50092 px, area 1385×686 at 41,214 (73.3% of the shot), in `list in complementary "Case brief"` |
| `case-truth` | changed 2 of 4 | desktop: 16373–50092 px, area 1385×686 at 41,214 (73.3% of the shot), in `list in complementary "Case brief"` |
| `home` | changed 4 of 4 | desktop: 21703–21744 px, area 816×555 at 41,328 (34.9% of the shot), in `list (ul.divide-y) in region "Needs you"`<br>phone: 251 px, area 300×276 at 41,568 (25.2% of the shot), in `div.space-y-4` |

**Text changes**

`case-calendar` (desktop dark, desktop light):

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- text: 55 / 55
+ text: 57 / 57
- paragraph: · 17 quiet days ·
+ button "12 Mar '26 Anhörungstermin AG Hamburg ⚑ OVERDUE Persönliche Anhörung der Eltern, Saal 127."
+ listitem:
+ listitem:
+ button "20 Apr '26 Erwiderung auf die Klageerwiderung ⚑ OVERDUE Stellungnahme zu den bestrittenen Tatsachen."
- button "01 Jun '26 Schriftsätze und Beweismittel bis 01.06.2026 einreichen ⚑ OVERDUE Duplik, Anlage K3, SV-Gutachten …
+ button "01 Jun '26 Schriftsätze und Beweismittel bis 01.06.2026 einreichen Duplik, Anlage K3, SV-Gutachten fristgerec…
- heading "Deadlines 7 mine" [level=3]:
… 36 more changed line(s)
```

`case-calendar` (phone dark, phone light):

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- text: 55 / 55
+ text: 57 / 57
- paragraph: · 17 quiet days ·
+ button "12 Mar '26 Anhörungstermin AG Hamburg ⚑ OVERDUE Persönliche Anhörung der Eltern, Saal 127."
+ listitem:
+ listitem:
+ button "20 Apr '26 Erwiderung auf die Klageerwiderung ⚑ OVERDUE Stellungnahme zu den bestrittenen Tatsachen."
- button "01 Jun '26 Schriftsätze und Beweismittel bis 01.06.2026 einreichen ⚑ OVERDUE Duplik, Anlage K3, SV-Gutachten …
+ button "01 Jun '26 Schriftsätze und Beweismittel bis 01.06.2026 einreichen Duplik, Anlage K3, SV-Gutachten fristgerec…
```

`case-costs`:

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- heading "Deadlines 7 mine" [level=3]:
- text: Deadlines 7
+ heading "Deadlines 8 mine" [level=3]:
+ text: Deadlines 8
- text: 122d late 01 Jun '26
- button "Mark Schriftsätze und Beweismittel bis 01.06.2026 einreichen done"
- button "Dismiss Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- button "Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- listitem:
- text: 108d late 15 Jun '26
… 27 more changed line(s)
```

`case-graph`:

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- heading "Deadlines 7 mine" [level=3]:
- text: Deadlines 7
+ heading "Deadlines 8 mine" [level=3]:
+ text: Deadlines 8
- text: 122d late 01 Jun '26
- button "Mark Schriftsätze und Beweismittel bis 01.06.2026 einreichen done"
- button "Dismiss Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- button "Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- listitem:
- text: 108d late 15 Jun '26
… 27 more changed line(s)
```

`case-review`:

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- heading "Deadlines 7 mine" [level=3]:
- text: Deadlines 7
+ heading "Deadlines 8 mine" [level=3]:
+ text: Deadlines 8
- text: 122d late 01 Jun '26
- button "Mark Schriftsätze und Beweismittel bis 01.06.2026 einreichen done"
- button "Dismiss Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- button "Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- listitem:
- text: 108d late 15 Jun '26
… 27 more changed line(s)
```

`case-truth`:

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- heading "Deadlines 7 mine" [level=3]:
- text: Deadlines 7
+ heading "Deadlines 8 mine" [level=3]:
+ text: Deadlines 8
- text: 122d late 01 Jun '26
- button "Mark Schriftsätze und Beweismittel bis 01.06.2026 einreichen done"
- button "Dismiss Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- button "Schriftsätze und Beweismittel bis 01.06.2026 einreichen"
- listitem:
- text: 108d late 15 Jun '26
… 27 more changed line(s)
```

`home`:

```diff
- button "Notifications, 17": "17"
+ button "Notifications, 18": "18"
- text: Deadlines 9 Triage 10 Processing 1 Active cases 3 Exposure €28.5k
+ text: Deadlines 10 Triage 10 Processing 1 Active cases 3 Exposure €28.5k
- text: 9 items
+ text: 10 items
+ link "Anhörungstermin AG Hamburg Persönliche Anhörung der Eltern, Saal 127. ADV-024-A · Vane v. Vane — Elternsorge AG…
+ /url: /cases/ADV-024-A
+ listitem:
- link "Stellungnahme zum VB-Bericht Verfahrensbeistand empfiehlt Wechselmodell — unsere Position darlegen. ADV-024-A ·…
+ link "Erwiderung auf die Klageerwiderung Stellungnahme zu den bestrittenen Tatsachen. ADV-024-A · Vane v. Vane — Elte…
- link "Schriftsätze und Beweismittel bis 01.06.2026 einreichen Duplik, Anlage K3, SV-Gutachten fristgerecht einreichen…
… 3 more changed line(s)
```
