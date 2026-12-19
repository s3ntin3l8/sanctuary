## Visual check

18 shots (5 scenes) compared: **10 changed** in 3 scene(s), 0 new, 0 removed, 8 identical.

| Scene | Result | Where and what |
| --- | --- | --- |
| `case-review` | changed 4 of 4 | desktop: 60–62 px, area 1210×91 at 157,63 (8.5% of the shot), in `combobox "Proceeding" (select.rounded-md)`<br>phone: 57–61 px, area 233×118 at 157,220 (8.4% of the shot), in `combobox "Proceeding" (select.rounded-md)` |
| `document` | changed 4 of 4 | desktop: 45–47 px, area 34×8 at 1185,22 (0% of the shot), in `span.font-mono in navigation "Document navigation"`<br>phone: 45–47 px, area 34×8 at 311,29 (0.1% of the shot), in `span.font-mono in navigation "Document navigation"` |
| `triage` | changed 2 of 4 | desktop: 886–1290 px, area 129×44 at 1125,406 (0.4% of the shot), in `span.min-w-0 in listitem "mail ib-0002 30 Sept '26 · email 3 docs…"` |

**Text changes**

`case-review` (desktop dark):

```diff
- option "Amtsgericht Hamburg · 003 F 426/25 (26)" [selected]
+ option "Amtsgericht Hamburg · 003 F 426/25 (27)" [selected]
- heading "Case spine 26" [level=2]
+ heading "Case spine 27" [level=2]
+ listitem:
+ button "Begleitschreiben AG Hamburg — Klageerwiderung 30 Sept '26"
```

`case-review` (desktop light, phone dark, phone light):

```diff
- option "Amtsgericht Hamburg · 003 F 426/25 (26)" [selected]
+ option "Amtsgericht Hamburg · 003 F 426/25 (27)" [selected]
- heading "Case spine 26 1 new" [level=2]
+ heading "Case spine 27 1 new" [level=2]
+ listitem:
+ button "Begleitschreiben AG Hamburg — Klageerwiderung 30 Sept '26"
```

`document`:

```diff
- /url: /document/2
- text: 3 / 26
+ /url: /document/3
+ text: 4 / 27
```

`triage`:

```diff
- text: 3 docs · 0 pp 3/3 [SEED] Kanzlei Müller — Klageerwiderung + Anlagen (teilweise bestätigt) 3 open items high ADV…
+ text: 3 docs · 0 pp 3/3 [SEED] Kanzlei Müller — Klageerwiderung + Anlagen (teilweise bestätigt) 3 open items high ADV…
```
