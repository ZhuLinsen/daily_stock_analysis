# Third-Party Notices

This repository includes software derived from third-party projects. The
following notice applies to the files identified below.

## AlphaSift

- Project: AlphaSift
- Source: https://github.com/ZhuLinsen/alphasift
- Referenced revision: `9f522747caafd3c0b1ddb7e14d5cf44c8580b6cf`
- US sector scan, momentum quality strategy, rank blending and industry caps adapted from revision `21814f836af34237818c58c559a002e29dec640d`.
- License: Apache License 2.0
- Included and modified files: `src/services/screening/**/*.py` and
  `src/services/screening/strategies/*.yaml` (excluding DSA-original files
  without an AlphaSift derivation header, such as `factor_mapping.py` and
  `strategies/us_liquid_momentum.yaml`)
- License copy: `src/services/screening/LICENSE`

The included code has been modified and integrated into
`daily_stock_analysis`. Per-file headers identify the source revision and
modification status.
