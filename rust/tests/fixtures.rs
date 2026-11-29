//! Every planner fixture in `spec/fixtures/`, byte for byte (spec section 10),
//! every hash fixture in `spec/fixtures/hash/` (section 16), every sample
//! fixture in `spec/fixtures/sample/` (section 14), every `pg_stats` fixture
//! in `spec/fixtures/pg-stats/` (section 13), every array text fixture in
//! `spec/fixtures/pg-array/` (section 12), and
//! the command line's output for the inputs of the planner, `pg_stats`,
//! sample and hash fixtures, which must be the Python command line's.
//! `make rust-conformance`, and the Rust leg of CI's conformance job, run
//! these tests.
//!
//! A fixture's `expected` leaves out the messages of warnings and errors,
//! whose wording is not part of the contract, so they are removed from the
//! plan before it is compared, after checking that each one is a non-empty
//! string.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};

use skewsplit::SPEC_VERSION;
use skewsplit::codecs::codec_for;
use skewsplit::error::SpecError;
use skewsplit::hashing::hash_plan;
use skewsplit::json::{self, Object, Value};
use skewsplit::pgarray::parse_values;
use skewsplit::pgstats::from_pg_stats;
use skewsplit::plan::error_value;
use skewsplit::planner::plan;
use skewsplit::sample::from_sample;

struct Fixture {
    name: String,
    input: Value,
    expected: Value,
}

/// The fixture folders this file runs, besides the planner fixtures at the top.
const RUN: [&str; 4] = ["hash", "pg-array", "pg-stats", "sample"];

/// The fixture folders this crate doesn't run yet, because it hasn't ported
/// what they test. A new folder fails
/// `every_fixture_folder_is_run_or_not_ported_yet` until it is run here or
/// listed.
const NOT_PORTED_YET: [&str; 0] = [];

fn fixture_folder() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../spec/fixtures")
}

/// The fixtures in a folder of `spec/fixtures/`, or at its top for `""`.
fn fixtures(folder: &str) -> Vec<Fixture> {
    let mut paths: Vec<_> = std::fs::read_dir(fixture_folder().join(folder))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| {
            path.extension()
                .is_some_and(|extension| extension == "json")
        })
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|path| {
            let mut fixture = json::parse(&std::fs::read_to_string(&path).unwrap()).unwrap();
            let Value::Object(object) = &mut fixture else {
                unreachable!("a fixture is an object");
            };
            Fixture {
                name: path.file_name().unwrap().to_string_lossy().into_owned(),
                input: object.remove("input").unwrap(),
                expected: object.remove("expected").unwrap(),
            }
        })
        .collect()
}

/// The value without the `message` of each warning and of the error, after
/// checking that each one is a non-empty string.
fn without_messages(mut value: Value) -> Value {
    let Value::Object(object) = &mut value else {
        return value;
    };
    if let Some(Value::Array(warnings)) = object.get("warnings").cloned() {
        let warnings = warnings
            .into_iter()
            .map(|mut warning| {
                if let Value::Object(fields) = &mut warning {
                    check_message(fields.remove("message").as_ref());
                }
                warning
            })
            .collect();
        object.insert("warnings", Value::Array(warnings));
    }
    if let Some(Value::Object(mut error)) = object.get("error").cloned() {
        check_message(error.remove("message").as_ref());
        object.insert("error", Value::Object(error));
    }
    value
}

fn check_message(message: Option<&Value>) {
    assert!(
        matches!(message, Some(Value::String(text)) if !text.is_empty()),
        "a message is a non-empty string, not {message:?}"
    );
}

#[test]
fn every_fixture_plans_byte_for_byte() {
    let fixtures = fixtures("");
    assert!(fixtures.len() >= 40);
    let (mut plans, mut errors) = (0, 0);
    for fixture in fixtures {
        let actual = match plan(&fixture.input) {
            Ok(result) => {
                plans += 1;
                result.to_value()
            }
            Err(error) => {
                errors += 1;
                error_value(&error)
            }
        };
        let actual = without_messages(actual);
        for indent in [None, Some(2)] {
            assert_eq!(
                actual.to_json(indent).unwrap(),
                fixture.expected.to_json(indent).unwrap(),
                "{}",
                fixture.name
            );
        }
    }
    assert!(
        plans >= 15 && errors >= 15,
        "{plans} plans, {errors} errors"
    );
}

#[test]
fn every_hash_fixture_plans_byte_for_byte() {
    let fixtures = fixtures("hash");
    assert!(fixtures.len() >= 20);
    let (mut plans, mut errors) = (0, 0);
    for fixture in fixtures {
        let actual = match hash_plan(&fixture.input) {
            Ok(result) => {
                plans += 1;
                result.to_value()
            }
            Err(error) => {
                errors += 1;
                error_value(&error)
            }
        };
        let actual = without_messages(actual);
        for indent in [None, Some(2)] {
            assert_eq!(
                actual.to_json(indent).unwrap(),
                fixture.expected.to_json(indent).unwrap(),
                "{}",
                fixture.name
            );
        }
    }
    assert!(
        plans >= 10 && errors >= 15,
        "{plans} plans, {errors} errors"
    );
}

/// A conversion's result as its fixtures write it: `{"spec_version": ...,
/// "input": {...}}` without the messages of the warnings in the input's
/// `source`, or the error without its message.
fn converted(result: Result<Value, SpecError>) -> Value {
    let mut input = match result {
        Ok(input) => input,
        Err(error) => return without_messages(error_value(&error)),
    };
    if let Value::Object(fields) = &mut input
        && let Some(source) = fields.remove("source")
    {
        fields.insert("source", without_messages(source));
    }
    let mut out = Object::new();
    out.insert("spec_version", Value::from(SPEC_VERSION));
    out.insert("input", input);
    Value::Object(out)
}

#[test]
fn every_sample_fixture_converts_byte_for_byte() {
    let fixtures = fixtures("sample");
    assert!(fixtures.len() >= 30);
    let (mut inputs, mut errors) = (0, 0);
    for fixture in fixtures {
        let actual = converted(from_sample(&fixture.input));
        if actual.get("error").is_some() {
            errors += 1;
        } else {
            inputs += 1;
        }
        for indent in [None, Some(2)] {
            assert_eq!(
                actual.to_json(indent).unwrap(),
                fixture.expected.to_json(indent).unwrap(),
                "{}",
                fixture.name
            );
        }
    }
    assert!(
        inputs >= 10 && errors >= 20,
        "{inputs} inputs, {errors} errors"
    );
}

#[test]
fn every_pg_stats_fixture_converts_byte_for_byte() {
    let fixtures = fixtures("pg-stats");
    assert!(fixtures.len() >= 40);
    let (mut inputs, mut errors) = (0, 0);
    for fixture in fixtures {
        let actual = converted(from_pg_stats(&fixture.input));
        if actual.get("error").is_some() {
            errors += 1;
        } else {
            inputs += 1;
        }
        for indent in [None, Some(2)] {
            assert_eq!(
                actual.to_json(indent).unwrap(),
                fixture.expected.to_json(indent).unwrap(),
                "{}",
                fixture.name
            );
        }
    }
    assert!(
        inputs >= 10 && errors >= 30,
        "{inputs} inputs, {errors} errors"
    );
}

#[test]
fn every_fixture_folder_is_run_or_not_ported_yet() {
    let mut folders: Vec<String> = std::fs::read_dir(fixture_folder())
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.is_dir())
        .map(|path| path.file_name().unwrap().to_string_lossy().into_owned())
        .collect();
    folders.sort();
    let mut known: Vec<&str> = RUN.iter().chain(&NOT_PORTED_YET).copied().collect();
    known.sort_unstable();
    assert_eq!(folders, known);
}

/// Read the text of a fixture's input as values of its type: the result of
/// spec section 12 as `{"spec_version": ..., "values": [...]}`, or an error.
fn read_array(input: &Value) -> Value {
    let read = || -> Result<Vec<String>, SpecError> {
        let type_name = input.get("type").and_then(Value::as_str).unwrap();
        let scale = input
            .get("scale")
            .and_then(Value::as_i128)
            .map(|scale| i64::try_from(scale).unwrap());
        let text = input.get("text").and_then(Value::as_str).unwrap();
        parse_values(text, &codec_for(type_name, scale)?)
    };
    match read() {
        Ok(values) => {
            let mut out = Object::new();
            out.insert("spec_version", Value::from(SPEC_VERSION));
            out.insert(
                "values",
                Value::Array(values.into_iter().map(Value::from).collect()),
            );
            Value::Object(out)
        }
        Err(error) => error_value(&error),
    }
}

#[test]
fn every_array_text_fixture_reads_byte_for_byte() {
    let fixtures = fixtures("pg-array");
    assert!(fixtures.len() >= 30);
    let (mut arrays, mut errors) = (0, 0);
    for fixture in fixtures {
        let actual = without_messages(read_array(&fixture.input));
        if actual.get("error").is_some() {
            errors += 1;
        } else {
            arrays += 1;
        }
        for indent in [None, Some(2)] {
            assert_eq!(
                actual.to_json(indent).unwrap(),
                fixture.expected.to_json(indent).unwrap(),
                "{}",
                fixture.name
            );
        }
    }
    assert!(
        arrays >= 10 && errors >= 15,
        "{arrays} arrays, {errors} errors"
    );
}

/// The formats of `skewsplit plan --format`.
const FORMATS: [&str; 4] = ["text", "json", "pyspark", "scala"];

/// Run `skewsplit plan <option> - --format <format>` with the input on
/// standard input.
fn plan_on_the_command_line(option: &str, input: &str, format: &str) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_skewsplit"))
        .args(["plan", option, "-", "--format", format])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("the binary runs");
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.as_bytes())
        .unwrap();
    child.wait_with_output().unwrap()
}

/// `tests/cli/python-outputs.json` has what the Python command line prints
/// for the input of each planner, `pg_stats`, sample and hash fixture, in
/// each format, and `test_conformance.py` checks that it is up to date. A
/// case's `option` is how the Rust command line reads its input, `--stats` if
/// it has none: `--pg-stats` and `--sample` convert it as Python does before
/// it is planned, and `--hash` plans hash predicates. A case with an option
/// has no `input`: it is that of the fixture
/// of the same name. The Rust command line must print the same, byte for
/// byte, or the same error line.
#[test]
fn the_command_line_prints_what_python_prints() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/cli/python-outputs.json");
    let file = json::parse(&std::fs::read_to_string(path).unwrap()).unwrap();
    let cases = file.get("cases").and_then(Value::as_array).unwrap();
    let names: Vec<&str> = cases
        .iter()
        .map(|case| case.get("name").and_then(Value::as_str).unwrap())
        .collect();
    let mut inputs = Vec::new();
    for folder in ["", "pg-stats", "sample", "hash"] {
        for fixture in fixtures(folder) {
            let name = if folder.is_empty() {
                fixture.name
            } else {
                format!("{folder}/{}", fixture.name)
            };
            assert!(names.contains(&name.as_str()), "{name}");
            inputs.push((name, fixture.input));
        }
    }
    let (mut plans, mut errors, mut converted, mut hashed) = (0, 0, 0, 0);
    for (case, name) in cases.iter().zip(names) {
        let option = case.get("option").and_then(Value::as_str);
        let input = match case.get("input") {
            Some(input) => input,
            None => inputs
                .iter()
                .find_map(|(fixture, input)| (fixture == name).then_some(input))
                .unwrap(),
        };
        let input = input.to_json(None).unwrap();
        for format in FORMATS {
            let output = plan_on_the_command_line(option.unwrap_or("--stats"), &input, format);
            let (stdout, stderr) = (
                String::from_utf8(output.stdout).unwrap(),
                String::from_utf8(output.stderr).unwrap(),
            );
            if let Some(error) = case.get("error").and_then(Value::as_str) {
                assert_eq!(output.status.code(), Some(3), "{name} {format}");
                assert_eq!(stdout, "", "{name} {format}");
                assert_eq!(stderr, format!("skewsplit: {error}\n"), "{name} {format}");
            } else {
                let expected = case.get(format).and_then(Value::as_str).unwrap();
                assert_eq!(output.status.code(), Some(0), "{name} {format}: {stderr}");
                assert_eq!(stdout, format!("{expected}\n"), "{name} {format}");
                assert_eq!(stderr, "", "{name} {format}");
            }
        }
        if case.get("error").is_some() {
            errors += 1;
        } else {
            plans += 1;
        }
        match option {
            Some("--hash") => hashed += 1,
            Some(_) => converted += 1,
            None => {}
        }
    }
    assert!(
        plans >= 70 && errors >= 90 && converted >= 80 && hashed >= 25,
        "{plans} plans, {errors} errors, {converted} converted, {hashed} hashed"
    );
}
