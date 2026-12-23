# Changelog

## [0.6.0](https://github.com/Diafyx/skewsplit/compare/rust-v0.5.0...rust-v0.6.0) (2026-12-22)


### ⚠ BREAKING CHANGES

* **spec:** in the Rust crate, skewsplit::codecs::TYPE_NAMES is now [&str; 12], with bpchar, where it was [&str; 11]. Code that names the array's length must change it, or use a slice. The Python API has no breaking change.

### Features

* **spec:** split char(n) columns into ranges (spec 1.6) ([#202](https://github.com/Diafyx/skewsplit/issues/202)) ([d2a3806](https://github.com/Diafyx/skewsplit/commit/d2a380609050e2be4dc077d45b3a859160885ad4)), closes [#199](https://github.com/Diafyx/skewsplit/issues/199)
* **spec:** split numeric columns without a declared scale (spec 1.5) ([#195](https://github.com/Diafyx/skewsplit/issues/195)) ([e3173b4](https://github.com/Diafyx/skewsplit/commit/e3173b4be15fe38b68f03c0d887b3ec21230cc06))

## [0.5.0](https://github.com/Diafyx/skewsplit/compare/rust-v0.4.0...rust-v0.5.0) (2026-12-20)


### ⚠ BREAKING CHANGES

* **spec:** in the Rust crate, skewsplit::codecs::Codec is no longer Copy, because the codec of text holds the input's texts. Borrow it or call clone() where it was copied. The Python API has no breaking change.

### Features

* **spec:** split float columns into ranges (spec 1.3) ([#165](https://github.com/Diafyx/skewsplit/issues/165)) ([69e2358](https://github.com/Diafyx/skewsplit/commit/69e2358b8c80895ee61aef732ac190b97f05a64b))
* **spec:** split text columns into ranges (spec 1.4) ([#179](https://github.com/Diafyx/skewsplit/issues/179)) ([111f1b5](https://github.com/Diafyx/skewsplit/commit/111f1b505e2125102d720eaa32becdee71ec8459)), closes [#176](https://github.com/Diafyx/skewsplit/issues/176)

## [0.4.0](https://github.com/Diafyx/skewsplit/compare/rust-v0.3.0...rust-v0.4.0) (2026-11-30)


### Features

* **spec:** split uuid columns into ranges (spec 1.2) ([#154](https://github.com/Diafyx/skewsplit/issues/154)) ([40d076e](https://github.com/Diafyx/skewsplit/commit/40d076e9c9acaf0be1ae826a3547e273340c2c31)), closes [#151](https://github.com/Diafyx/skewsplit/issues/151)

## [0.3.0](https://github.com/Diafyx/skewsplit/compare/rust-v0.2.0...rust-v0.3.0) (2026-11-30)


### Features

* **cli:** plan from PostgreSQL's statistics or a sample with the Rust command line ([#141](https://github.com/Diafyx/skewsplit/issues/141)) ([7771c65](https://github.com/Diafyx/skewsplit/commit/7771c65015f8db3905c2cb39776a85918ee8a2e1))
* **cli:** plan hash predicates with the Rust command line ([#148](https://github.com/Diafyx/skewsplit/issues/148)) ([8916661](https://github.com/Diafyx/skewsplit/commit/891666129b45f00958b6febf22c3ba984a8624f9)), closes [#143](https://github.com/Diafyx/skewsplit/issues/143)
* **rust:** build a planner input in code, and document the library ([#139](https://github.com/Diafyx/skewsplit/issues/139)) ([cd1d2ab](https://github.com/Diafyx/skewsplit/commit/cd1d2ab80cdbc32ac228bbcee6646d4ab86d907e)), closes [#137](https://github.com/Diafyx/skewsplit/issues/137)

## [0.2.0](https://github.com/Diafyx/skewsplit/compare/rust-v0.1.0...rust-v0.2.0) (2026-11-27)


### Features

* **rust:** port the hash planner to the core ([#129](https://github.com/Diafyx/skewsplit/issues/129)) ([b022671](https://github.com/Diafyx/skewsplit/commit/b0226716800380f9eba7bfba2b46ba373f7dda7d)), closes [#124](https://github.com/Diafyx/skewsplit/issues/124)
* **rust:** port the pg_stats conversion to the core ([#132](https://github.com/Diafyx/skewsplit/issues/132)) ([2194fec](https://github.com/Diafyx/skewsplit/commit/2194fec1d51d2c16d1906533c8a906ec29e491fb)), closes [#126](https://github.com/Diafyx/skewsplit/issues/126)
* **rust:** port the sample conversion to the core ([#131](https://github.com/Diafyx/skewsplit/issues/131)) ([da37cb8](https://github.com/Diafyx/skewsplit/commit/da37cb88c061df24b16076c9f8744061430130f5)), closes [#125](https://github.com/Diafyx/skewsplit/issues/125)

## 0.1.0 (2026-11-26)


### Features

* **rust:** plan from a stats file on the command line ([#108](https://github.com/Diafyx/skewsplit/issues/108)) ([7a6ec84](https://github.com/Diafyx/skewsplit/commit/7a6ec84e948a29d7f17b8d15b44b4cec4503a24b)), closes [#37](https://github.com/Diafyx/skewsplit/issues/37)
* **rust:** port the planner input checks ([#92](https://github.com/Diafyx/skewsplit/issues/92)) ([6cefed6](https://github.com/Diafyx/skewsplit/commit/6cefed628638e370bc6fad134c3d9afde5afb513)), closes [#90](https://github.com/Diafyx/skewsplit/issues/90)
* **rust:** port the range planner, the plan and the report ([#93](https://github.com/Diafyx/skewsplit/issues/93)) ([6baea5a](https://github.com/Diafyx/skewsplit/commit/6baea5a374858649cb69f9c268ae50a0a2640761)), closes [#33](https://github.com/Diafyx/skewsplit/issues/33)
* **rust:** port the typed value codecs ([#87](https://github.com/Diafyx/skewsplit/issues/87)) ([ed252ca](https://github.com/Diafyx/skewsplit/commit/ed252caaa9325d913b0c521bc09355621fa615df)), closes [#32](https://github.com/Diafyx/skewsplit/issues/32)
* **rust:** read and write JSON as Python's json module does ([#91](https://github.com/Diafyx/skewsplit/issues/91)) ([d255c28](https://github.com/Diafyx/skewsplit/commit/d255c287c3f38320c4e26a8efac42022c544020f)), closes [#89](https://github.com/Diafyx/skewsplit/issues/89)
* **rust:** read PostgreSQL's array text as the Python core does ([#102](https://github.com/Diafyx/skewsplit/issues/102)) ([3f57a1f](https://github.com/Diafyx/skewsplit/commit/3f57a1f78a9034e603a261e59a65c9e9fba0a2ca)), closes [#36](https://github.com/Diafyx/skewsplit/issues/36)
* **rust:** write a plan's PySpark and Scala snippets as the Python core does ([#106](https://github.com/Diafyx/skewsplit/issues/106)) ([750c400](https://github.com/Diafyx/skewsplit/commit/750c400ae2fb7fdbc28366b15bcc41809f368860)), closes [#105](https://github.com/Diafyx/skewsplit/issues/105)
