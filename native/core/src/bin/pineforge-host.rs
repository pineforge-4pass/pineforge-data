//! A stand-in for the program: it proves that a program reaches every system and starts.

use std::process::ExitCode;

const HELP: &str = "\
Usage: pineforge-host [--help | --version]

A stand-in that only tells its version.
";

fn main() -> ExitCode {
    let words: Vec<String> = std::env::args().skip(1).collect();
    match words.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        ["--version"] => println!("pineforge-host {}", env!("PINEFORGE_HOST_VERSION")),
        ["--help"] => print!("{HELP}"),
        _ => {
            eprint!("{HELP}");
            return ExitCode::from(2);
        }
    }
    ExitCode::SUCCESS
}
