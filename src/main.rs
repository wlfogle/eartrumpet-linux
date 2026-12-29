mod leveling;

use std::io::{self, Read, Write};
use std::path::PathBuf;
use std::process::{Command, ExitCode};

fn process_audio() -> io::Result<()> {
    process_stream(io::stdin().lock(), io::stdout().lock())
}

fn process_stream(mut input: impl Read, mut output: impl Write) -> io::Result<()> {
    let mut processor = leveling::Leveler::new(48_000);
    let mut buffer = [0_u8; 3840];
    let mut pending = Vec::with_capacity(3848);
    loop {
        let count = input.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        pending.extend_from_slice(&buffer[..count]);
        let complete = pending.len() / 8 * 8;
        let mut result = Vec::with_capacity(complete);
        for frame in pending[..complete].as_chunks::<8>().0 {
            let stereo = [
                f32::from_le_bytes(frame[..4].try_into().unwrap()),
                f32::from_le_bytes(frame[4..8].try_into().unwrap()),
            ];
            for sample in processor.process(stereo) {
                result.extend_from_slice(&sample.to_le_bytes());
            }
        }
        output.write_all(&result)?;
        output.flush()?;
        pending.drain(..complete);
    }
    if !pending.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "incomplete stereo float32 frame",
        ));
    }
    for _ in 0..processor.lookahead_frames() {
        for sample in processor.process([0.0; 2]) {
            output.write_all(&sample.to_le_bytes())?;
        }
    }
    output.flush()
}

fn frontend() -> Result<i32, Box<dyn std::error::Error>> {
    let installed = std::env::current_exe()?
        .parent()
        .ok_or("missing application directory")?
        .join("eartrumpet.py");
    let script = if installed.is_file() {
        installed
    } else {
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("app/eartrumpet.py")
    };
    if !script.is_file() {
        return Err("EarTrumpet frontend missing; reinstall the application".into());
    }
    let status = Command::new("/usr/bin/python3")
        .arg(script)
        .args(std::env::args_os().skip(1))
        .env("EARTRUMPET_ENGINE", std::env::current_exe()?)
        .status()?;
    Ok(status.code().unwrap_or(1))
}

fn main() -> ExitCode {
    if std::env::args().nth(1).as_deref() == Some("--process-audio") {
        return match process_audio() {
            Ok(()) => ExitCode::SUCCESS,
            Err(error) if error.kind() == io::ErrorKind::BrokenPipe => ExitCode::SUCCESS,
            Err(error) => {
                eprintln!("EarTrumpet audio engine: {error}");
                ExitCode::FAILURE
            }
        };
    }
    match frontend() {
        Ok(0) => ExitCode::SUCCESS,
        Ok(_) => ExitCode::FAILURE,
        Err(error) => {
            eprintln!("EarTrumpet: {error}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod streaming_tests {
    use super::*;

    struct ShortReads<'a>(&'a [u8]);

    impl Read for ShortReads<'_> {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            let size = buffer.len().min(3).min(self.0.len());
            buffer[..size].copy_from_slice(&self.0[..size]);
            self.0 = &self.0[size..];
            Ok(size)
        }
    }

    #[test]
    fn partial_reads_preserve_frames_and_delay_tail() {
        let input = [0.1_f32, -0.2].repeat(1000);
        let bytes: Vec<u8> = input.iter().flat_map(|value| value.to_le_bytes()).collect();
        let mut regular = Vec::new();
        let mut fragmented = Vec::new();
        process_stream(bytes.as_slice(), &mut regular).unwrap();
        process_stream(ShortReads(&bytes), &mut fragmented).unwrap();
        assert_eq!(regular, fragmented);
        assert_eq!(regular.len(), (1000 + 240) * 8);
    }

    #[test]
    fn incomplete_frame_is_an_error() {
        assert_eq!(
            process_stream([0_u8; 7].as_slice(), Vec::new())
                .unwrap_err()
                .kind(),
            io::ErrorKind::InvalidData
        );
    }
}
