//! Linked-stereo RMS gain riding followed by a 5 ms lookahead peak limiter.
//! This levels amplitude, not perceptual/EBU integrated loudness.
use std::collections::VecDeque;

pub struct Leveler {
    energy: f64,
    gain: f64,
    limiter: f64,
    energy_alpha: f64,
    gain_up: f64,
    gain_down: f64,
    release: f64,
    delay: usize,
    queue: VecDeque<[f64; 2]>,
    peaks: VecDeque<(u64, f64)>,
    sequence: u64,
}

impl Leveler {
    pub fn new(rate: usize) -> Self {
        assert!(rate > 0);
        let coefficient = |seconds: f64| 1.0 - (-1.0 / (rate as f64 * seconds)).exp();
        let delay = (rate / 200).max(1);
        Self {
            energy: 0.0,
            gain: 1.0,
            limiter: 1.0,
            energy_alpha: coefficient(0.25),
            gain_up: coefficient(0.6),
            gain_down: coefficient(0.08),
            release: coefficient(0.1),
            delay,
            queue: VecDeque::with_capacity(delay + 2),
            peaks: VecDeque::with_capacity(delay + 2),
            sequence: 0,
        }
    }

    pub fn lookahead_frames(&self) -> usize {
        self.delay
    }

    pub fn process(&mut self, input: [f32; 2]) -> [f32; 2] {
        let clean = input.map(|sample| {
            if sample.is_finite() {
                f64::from(sample).clamp(-32.0, 32.0)
            } else {
                0.0
            }
        });
        let energy = (clean[0] * clean[0] + clean[1] * clean[1]) * 0.5;
        self.energy += self.energy_alpha * (energy - self.energy);
        // Gate at -60 dBFS; do not turn digital silence into rising background gain.
        if energy > 1e-6 && self.energy > 1e-6 {
            // Target -18 dBFS RMS, maximum +18 dB / minimum -24 dB gain.
            let desired = (0.125_892_54 / self.energy.sqrt()).clamp(0.063_095_73, 7.943_282);
            let alpha = if desired < self.gain {
                self.gain_down
            } else {
                self.gain_up
            };
            self.gain += alpha * (desired - self.gain);
        }
        let amplified = clean.map(|sample| sample * self.gain);
        let peak = amplified[0].abs().max(amplified[1].abs());
        while self.peaks.back().is_some_and(|entry| entry.1 <= peak) {
            self.peaks.pop_back();
        }
        self.peaks.push_back((self.sequence, peak));
        self.queue.push_back(amplified);
        self.sequence += 1;
        if self.queue.len() <= self.delay {
            return [0.0; 2];
        }
        let oldest = self.sequence - self.queue.len() as u64;
        while self.peaks.front().is_some_and(|entry| entry.0 < oldest) {
            self.peaks.pop_front();
        }
        let window_peak = self.peaks.front().map_or(0.0, |entry| entry.1);
        let ceiling = 0.891_250_9; // -1 dBFS sample peak
        let desired = if window_peak > ceiling {
            ceiling / window_peak
        } else {
            1.0
        };
        if desired < self.limiter {
            self.limiter = desired;
        } else {
            self.limiter += self.release * (desired - self.limiter);
        }
        self.queue
            .pop_front()
            .unwrap()
            .map(|sample| (sample * self.limiter).clamp(-ceiling, ceiling) as f32)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tone(leveler: &mut Leveler, amplitude: f32, seconds: usize) -> f64 {
        let mut sum = 0.0;
        let mut count = 0;
        for i in 0..48_000 * seconds {
            let signal = amplitude * (std::f32::consts::TAU * 440.0 * i as f32 / 48_000.0).sin();
            let output = leveler.process([signal; 2]);
            if i >= 48_000 * (seconds - 1) {
                sum += f64::from(output[0]).powi(2);
                count += 1;
            }
        }
        (sum / f64::from(count)).sqrt()
    }

    #[test]
    fn quiet_and_loud_sources_converge() {
        let quiet = tone(&mut Leveler::new(48_000), 0.04, 6);
        let loud = tone(&mut Leveler::new(48_000), 0.8, 6);
        assert!((20.0 * (quiet / loud).log10()).abs() < 0.5);
        assert!((20.0 * quiet.log10() + 18.0).abs() < 0.5);
    }

    #[test]
    fn transitioning_sources_recover() {
        let mut leveler = Leveler::new(48_000);
        tone(&mut leveler, 0.04, 4);
        let loud = tone(&mut leveler, 0.8, 4);
        let quiet = tone(&mut leveler, 0.04, 6);
        assert!((20.0 * (quiet / loud).log10()).abs() < 1.0);
    }

    #[test]
    fn silence_stays_silent_without_gain_runaway() {
        let mut leveler = Leveler::new(48_000);
        for _ in 0..480_000 {
            assert_eq!(leveler.process([0.0; 2]), [0.0; 2]);
        }
        assert_eq!(leveler.gain, 1.0);
    }

    #[test]
    fn loud_transients_never_exceed_ceiling() {
        let mut leveler = Leveler::new(48_000);
        tone(&mut leveler, 0.03, 3);
        for i in 0..96_000 {
            let input = if i % 997 == 0 {
                [12.0, -20.0]
            } else {
                [0.01, -0.02]
            };
            for output in leveler.process(input) {
                assert!(output.is_finite() && output.abs() <= 0.891_251);
            }
        }
    }

    #[test]
    fn stereo_balance_preserved() {
        let mut leveler = Leveler::new(48_000);
        for _ in 0..48_000 {
            let [left, right] = leveler.process([0.1, 0.2]);
            assert!((right - 2.0 * left).abs() < 1e-6);
        }
    }

    #[test]
    fn non_finite_samples_cannot_poison_state() {
        let mut leveler = Leveler::new(48_000);
        for input in [[f32::NAN, f32::INFINITY], [f32::NEG_INFINITY, 0.0]] {
            assert_eq!(leveler.process(input), [0.0; 2]);
        }
        assert!(tone(&mut leveler, 0.2, 2).is_finite());
    }

    #[test]
    fn bounded_gain_for_near_silence() {
        let mut leveler = Leveler::new(48_000);
        tone(&mut leveler, 0.002, 4);
        assert!(leveler.gain <= 7.943_282);
    }

    #[test]
    fn lookahead_is_five_milliseconds() {
        let mut leveler = Leveler::new(48_000);
        assert_eq!(leveler.lookahead_frames(), 240);
        assert_eq!(leveler.process([0.1; 2]), [0.0; 2]);
        for _ in 1..240 {
            assert_eq!(leveler.process([0.0; 2]), [0.0; 2]);
        }
        assert!(leveler.process([0.0; 2])[0] > 0.0);
    }
}
