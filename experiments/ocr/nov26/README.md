# Clash OCR font study, November 2026

## What the bot sees

Comicraft identifies You Blockhead as the basis of the Clash of Clans branding and game graphics. The type designer describes a condensed version. Neither source establishes the font of every Settings or Supercell ID screen. Capture the actual rendered text at native resolution for training. [Comicraft](https://comicraft.com/portfolio/clash-of-clans-fonts/) · [John Roshell](https://swelltype.com/custom-fonts/clash-of-clans)

The 1853 × 1048 recordings show distinct reading conditions.

- The resource HUD uses bold white numerals with a dark outline over translucent bars. In one dark-elixir crop the bright interiors were 20–22 pixels tall. Gold, purple and terrain show through the bars.
- Opponent loot uses tinted fill and a dark outline over scenery. Grouping spaces occur inside a single number. Transcribe the full integer in display order.
- My Army uses white fractions on brown panels, often beside an icon or a red alert. Troop, spell and Clan Castle counts each have their own row.
- The chat request uses light letters on a dark bubble and a progress stripe. Its glyph interiors measured 17–18 pixels in a filled request. The donation panel uses dark text on a pale background. A displayed panel header of 0/40 and a dim request bubble of 0/20 occur in the same frame. Record field and foreground context before interpreting either fraction.
- Account tags have a separate alphabet and reader. King War’s cyan Settings tag contains both a tailed Q and a closed 0 in the same line. The existing native tag fixture covers this confusion. Preserve leading characters, compare independent reads and keep tag references separate from numeric training.

Tesseract recommends choosing segmentation for the cropped region and inspecting preprocessing before retraining. The experiment uses the bot’s own segmented-digit matcher so each accepted example can be traced to its crop. [Tesseract quality guide](https://tesseract-ocr.github.io/tessdoc/ImproveQuality.html)

## Reproduce the experiment

From the repository root, with the project dependencies installed, choose a fresh output directory.

    python scripts/train_reviewed_ocr.py experiments/ocr/nov26/lines.json data/models/ocr/my-study

The command fits per-field glyph banks using the 15 training lines, then evaluates 16 held-out regions from two other sessions. The crop manifest includes a pixel box in the source screenshot, session, field, transcription, split and crop hash. Null marks an inspected empty region. Add a native PNG crop and its reviewed manifest entry to extend the corpus. Keep complete sessions in one split and remove duplicate crops and repeated field values across splits. Inspect character boundaries before adding a training line. Failed segmentation is listed in the evaluation output.

The trainer emits compressed template banks and evaluation.json. It compares the existing crop reader, a two-threshold foreground mask, and the same mask with learned templates. The fallback requires two agreeing numeric reads and only runs after the baseline abstains. For balances the baseline is balance_amount, for army rows it is _capacity_area, and for opponent loot it is the generic read_digits matcher. This measures recognition on selected crops. Full-screen field localization, scene detection, bot action outcomes and premium-currency decisions are outside this experiment.

## Results

On the two held-out sessions the candidate read all 13 numeric lines and rejected all three empty regions. The baseline read 12 and abstained once. The recovered line was 783298 gold in the opponent loot display. Masking alone still abstained. Both readers got the seven balances and three army fractions right. The three empty regions came from one reward screenshot. This is an exploratory result from one device resolution and a small, visually selected sample. The candidate banks remain offline.

Four archived donation screenshots add two filled chat rows, two rows dimmed behind an open panel and two panel-header crops. On the production image the fast Tesseract row reader abstained on both foreground 20/20 rows. Its three variants read 20/20, 20/20 and 0/20. It returned 0/20 on each dimmed row. These crop reads do not establish a missed or completed donation. Replay the four rows on a system with Tesseract and English data.

    python experiments/ocr/nov26/replay_donation_rows.py

The next collection priority is unobstructed, actionable chat rows with different fill counts, particularly pairs differing only in the leading digit. Include green Donate buttons, filled requests and covered rows as separate contexts. Keep the disagreement check in place. Account names, building names, red prices and laboratory timers need their own labeled line sets before their recognition accuracy can be measured.
