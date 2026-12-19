## Visual check

20 shots (5 scenes) compared: **4 changed** in 1 scene(s), 0 new, 0 removed, 16 identical.

| Scene | Result | Where and what |
| --- | --- | --- |
| `settings-ai` | changed 4 of 4 | desktop: 25567–30355 px, area 720×720 at 296,180 (40% of the shot), in `div.mt-4`<br>phone: 4232–5774 px, area 310×279 at 80,557 (26.3% of the shot), in `section.rounded-2xl` |

**Text changes**

`settings-ai`:

```diff
- list
+ list:
+ listitem:
+ text: Anthropic (demo) http://127.0.0.1:9 · Chat, Embeddings, OCR
+ button "Test"
+ button "Edit"
- text: Chat — no model —
+ text: Chat — no model — Cannot reach provider at http://127.0.0.1:9.
- combobox "Endpoint" [disabled]:
- option "No endpoints" [selected]
+ combobox "Endpoint":
+ option "Anthropic (demo)" [selected]
… 56 more changed line(s)
```
