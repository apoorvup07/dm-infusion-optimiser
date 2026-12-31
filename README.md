# DM Infusion Optimiser

A Python desktop app that automates mould-filling simulations for vacuum infusion of composite parts. It generates distribution-media (DM) layouts, runs the LIMS solver unattended, and scores each layout by how much of the part is still dry when resin reaches the vent.

I built it for my MSc Aerospace Engineering dissertation at the University of Sheffield (2026).

![Layout studio and results page](docs/images/ui.png)

*Screenshots from a development demo, not from the results below.*

## The problem

A distribution medium is a highly permeable layer that spreads resin quickly over the top of a part. If the resin on top reaches the vent before the lower plies are wet, dry spots are left inside. The layout of that layer decides whether an infusion is both fast and complete, and testing layouts by hand is slow and repetitive.

## What it does

- **Layouts:** 42 parametric shape options with coverage, placement and orientation, or cell-by-cell editing on an 18 × 18 grid.
- **Unattended runs:** writes the candidate model and the LBASIC script, calls LIMS, and logs every run to its own folder and a master CSV. Interrupted batches can resume.
- **Checks:** the base model is fingerprinted and never modified. Runs with missing results or no flow are reported as failed, not as bad designs.
- **Results:** vent arrival time, unfilled volume, pressure maps, and a 2D/3D replay of the flow front.
- **Search:** k-means++ partitioning with depth-first search, and race-tracking scenarios, following Sas, Šimáček and Advani (2015). These were tested during development but not used in the results below.

![Workflow](docs/images/workflow.png)

## Results

The model was a 1 m × 1 m × 10 mm preform with a line inlet. A layout passes if no more than 2% of the volume is unfilled at vent arrival.

| Layout | DM coverage | Vent arrival (s) | Unfilled volume | Result |
|---|---|---|---|---|
| No DM | 0% | 27,815 | 1.28% | Pass, slow |
| Full DM | 100% | 1,555 | 30.37% | Fail |
| Band stopping 56 mm short of the vent | 90% | 2,934 | 1.60% | Pass, 9.5× faster than no DM |
| X shape | 31% | 9,823 | 0.00% | Pass, 2.8× faster than no DM |

Where the DM sits mattered more than how much was used. DM bands that reached the vent edge left 12–37% unfilled; bands that stopped short left 0.25–3.4%.

![Fill time against unfilled volume](docs/images/tradeoff.png)

All 60 logged runs are in [`data/results_summary.csv`](data/results_summary.csv).

**Limits:** these are simulations, not physical experiments. The mesh is coarse, so near the 2% limit the unfilled volume comes down to a single row of nodes. The results apply to this flat plate and should not be read as general design values.

## Try it

You need Python 3.10 or later with Tkinter. There are no other runtime dependencies.

```bash
python tools/make_sample_model.py sample_plate.dmp
python app/dm_infusion_optimizer.py inspect sample_plate.dmp
python app/dm_infusion_optimizer.py preview sample_plate.dmp --shape X --coverage 30 --svg x.svg
python app/dm_infusion_optimizer.py
```

The last command opens the app. The sample plate is synthetic and has not been run in LIMS.

**Running simulations needs Windows and your own licensed copy of LIMS** (developed with 5.0.8 R03). The app looks in `C:\lhome`; set `LIMS_HOME` or `LIMS_EXE` if yours is elsewhere. LIMS and the original dissertation model are not included here.

Tests: `pip install pytest && python -m pytest`

Windows build: `pip install pyinstaller && pyinstaller DM_Infusion_Optimiser.spec`

## Reference

H. S. Sas, P. Šimáček and S. G. Advani, "A methodology to reduce variability during vacuum infusion with optimized design of distribution media," *Composites Part A*, vol. 78, pp. 223–233, 2015. [doi:10.1016/j.compositesa.2015.08.011](https://doi.org/10.1016/j.compositesa.2015.08.011)

## Credits

Supervised by Dr Hatice S Sas, University of Sheffield. LIMS is developed at the University of Delaware; this project is independent of it.

Claude (Anthropic) was used to write and debug code, and to process results and produce figures. I set up and ran the simulations.

## Licence

[MIT](LICENSE). This covers the code in this repository, not LIMS.
