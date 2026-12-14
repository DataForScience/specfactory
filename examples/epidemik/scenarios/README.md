# epidemik hidden scenarios (outline)

The real suite stays private: publishing it would let it leak into what agents can read.
This is the shape that worked for epidemik, built on the packaged `conftest.py`
(`specfactory scenarios init epidemik`):

| Category | What it checks |
| --- | --- |
| conservation | total population constant in closed models (ODE and stochastic) |
| positivity | no compartment goes negative |
| threshold | R0 < 1 dies out, R0 > 1 takes off |
| final_size | SIR final size matches the closed-form equation |
| endemic | SIS/SIRS settle at the analytic endemic equilibrium |
| r0 | `R0()` matches next-generation-matrix values, incl. multi-stage models |
| stochastic_mean | seeded stochastic means stay within 4 standard errors of the ODE |
| round_trip | save/load reproduces the model exactly |
| network_threshold | network epidemics respect the degree-based threshold |
| travel | metapopulation travel conserves people and moves them as configured |
| regression | trajectories match saved fixtures from a trusted commit |

Fixed seeds (`SEEDS` in conftest) keep every stochastic check reproducible. A planted-bug
run (`specfactory eval mutants epidemik mutants.toml`) showed why layers matter: the
stochastic-mean scenarios missed "rates 10% low"; only the regression fixtures caught it.
