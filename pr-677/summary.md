## Visual check

70 shots (18 scenes) compared: **24 changed** in 6 scene(s), 0 new, 0 removed, 46 identical.

| Scene | Result | Where and what |
| --- | --- | --- |
| `case-brief-stale` | changed 4 of 4 | desktop: 330–346 px, area 135×7 at 393,186 (0.1% of the shot), in `div.font-mono`<br>phone: 97–99 px, area 64×7 at 113,594 (0.1% of the shot), in `div.font-mono` |
| `case-review` | changed 4 of 4 | desktop: 332–359 px, area 184×10 at 393,185 (0.1% of the shot), in `div.font-mono`<br>phone: 27–28 px, area 15×7 at 113,636 (0% of the shot), in `span.block in button "Bericht Verfahrensbeistand 08 Apr '26 o…"` |
| `document-booked-cost` | changed 4 of 4 | desktop: 66–67 px, area 33×8 at 389,11 (0% of the shot), in `span.whitespace-nowrap`<br>phone: 1275–1297 px, area 138×41 at 101,11 (1.7% of the shot), in `div.font-mono` |
| `document-second-opinion` | changed 4 of 4 | desktop: 45–46 px, area 32×8 at 377,11 (0% of the shot), in `span.whitespace-nowrap`<br>phone: 850–879 px, area 172×25 at 101,11 (1.3% of the shot), in `div.font-mono` |
| `document` | changed 4 of 4 | desktop: 64 px, area 33×8 at 389,11 (0% of the shot), in `span.whitespace-nowrap`<br>phone: 23698–30448 px, area 334×442 at 56,11 (44.8% of the shot), in `div.reader` |
| `triage-split` | changed 4 of 4 | desktop: 20484–21230 px, area 507×265 at 97,318 (10.4% of the shot), in `div.flex in listitem "mail ib-0012 01 Oct '26 · email 2 docs …"`<br>phone: 129–133 px, area 115×10 at 81,434 (0.3% of the shot), in `div.font-mono in listitem "mail ib-0012 01 Oct '26 · email 2 docs …"` |

**Text changes**

`case-brief-stale`:

```diff
- text: "#d-65 · own · statement significant"
+ text: d-65 · own · statement significant
```

`case-review`:

```diff
- text: "#d-68 · opposing · annex · 4 pp informational"
+ text: d-68 · opposing · annex · 4 pp informational
```

`document-booked-cost`:

```diff
- text: ADV-024-A › Amtsgericht Hamburg · 003 F 426/25
+ text: ADV-024-A › Amtsgericht Hamburg · 003 F 426/25 · d-50
```

`document-second-opinion`:

```diff
- text: ADV-031-B › Landgericht Berlin · 14 O 123/25
+ text: ADV-031-B › Landgericht Berlin · 14 O 123/25 · d-63
```

`document`:

```diff
- text: ADV-024-A › Amtsgericht Hamburg · 003 F 426/25
+ text: ADV-024-A › Amtsgericht Hamburg · 003 F 426/25 · d-30
```

`triage-split`:

```diff
- button "Schriftsatz-Konvolut Teil 1 awaiting split needs review 4 pp": Schriftsatz-Konvolut Teil 1 awaiting split 4 pp
+ button "Schriftsatz-Konvolut Teil 1 d-69 awaiting split needs review 4 pp": Schriftsatz-Konvolut Teil 1 d-69 awaiting…
- button "Schriftsatz-Konvolut Teil 2 awaiting split needs review 4 pp": Schriftsatz-Konvolut Teil 2 awaiting split 4 pp
+ button "Schriftsatz-Konvolut Teil 2 d-70 awaiting split needs review 4 pp": Schriftsatz-Konvolut Teil 2 d-70 awaiting…
- text: "#d-69 · opposing · annex · 4 pp informational"
+ text: d-69 · opposing · annex · 4 pp informational
```
