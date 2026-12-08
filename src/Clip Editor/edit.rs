use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};

use anyhow::{anyhow, bail, Context, Result};
use ffmpeg_next::{codec, decoder, encoder, filter, format, frame, media, Packet, Rational, Stream};
use ffmpeg_next::format::context::Input;
use ffmpeg_next::format::context::Output;
use ffmpeg_next::Rescale;

use crate::debug;

fn stream_bit_rate(stream: &Stream) -> usize {
    unsafe {
        (*stream.parameters().as_ptr()).bit_rate.max(0) as usize
    }
}

#[derive(Clone)]
pub struct EditConfig {
    pub main_video_stream: Option<usize>,
    pub trim_start: Option<f64>,
    pub trim_end: Option<f64>,
    pub target_bytes: Option<u128>,
}

impl EditConfig {
    pub fn new() -> Self {
        Self {
            main_video_stream: None,
            trim_start: None,
            trim_end: None,
            target_bytes: None,
        }
    }

    pub fn edit(
        &self,
        input: &mut Input,
        output: &mut Output,
        stream_volumes: &HashMap<usize, f32>,
        global_volume: f32,
        percent_2_decimals: Arc<AtomicU32>,
    ) -> Result<()> {
        let start = self.trim_start.unwrap_or(0.0);
        let end = self.trim_end;
        if !start.is_finite() || start < 0.0 || end.is_some_and(|e| !e.is_finite() || e <= start) {
            bail!("Invalid trim range");
        }
        let input_duration = input.duration() as f64 / ffmpeg_next::ffi::AV_TIME_BASE as f64;
        let duration = end.unwrap_or(input_duration).min(input_duration) - start;

        let original_video_bit_rate = self.main_video_stream
            .and_then(|id| input.stream(id))
            .map(|s| stream_bit_rate(&s))
            .filter(|&rate| rate > 0);
        debug!(original_video_bit_rate);

        let original_audio_bit_rate = input.streams()
            .filter(|s| {
                s.parameters().medium() == media::Type::Audio
                && stream_volumes.get(&s.index()).copied().unwrap_or(1.0) * global_volume != 0.0
            })
            .map(|s| stream_bit_rate(&s))
            .max()
            .filter(|&rate| rate > 0);
        debug!(original_audio_bit_rate);

        let total_bit_rate = self.target_bytes.map(|bytes| -> Result<_> {
            let overhead = (bytes / 20).max(64 * 1024);

            let rate = bytes
                .checked_sub(overhead).context("I feel like that's a bit small for a whole video file, don't you think?")?
                .saturating_mul(8)
                .saturating_mul(90)
                .saturating_div(100)
                .checked_div(duration.ceil() as u128).context("Invalid duration of 0")?;

            Ok(rate.min(usize::MAX as u128) as usize)
        }).transpose()?;

        let has_video = self.main_video_stream.is_some();

        let has_audio = input.streams().any(|s| {
            s.parameters().medium() == media::Type::Audio
                && stream_volumes.get(&s.index()).copied().unwrap_or(1.0)
                * global_volume != 0.0
        });

        let (video_bit_rate, audio_bit_rate) = match total_bit_rate {
            Some(total) => match (has_video, has_audio) {
                (true, true) => {
                    match (original_video_bit_rate, original_audio_bit_rate) {
                        (Some(video), Some(audio)) => {
                            let original_total = video.saturating_add(audio);
                            let factor = (total as f64 / original_total as f64).min(1.0);

                            (
                                Some((video as f64 * factor) as usize),
                                Some((audio as f64 * factor) as usize),
                            )
                        }
                        _ => {
                            let audio = total / 5;
                            (Some(total - audio), Some(audio))
                        }
                    }
                }
                (true, false) => (Some(total), None),
                (false, true) => (None, Some(total)),
                (false, false) => (None, None),
            },
            None => (original_video_bit_rate, original_audio_bit_rate),
        };

        let mut video = self.main_video_stream.map(|id| -> Result<_> {
            let stream = input.stream(id).ok_or_else(|| anyhow!("Video stream not found"))?;
            if stream.parameters().medium() != media::Type::Video {
                bail!("Selected stream is not video");
            }
            VideoProcessor::new(
                &stream,
                output,
                start,
                end,
                debug!(video_bit_rate),
            )
        }).transpose()?;

        let mut audio = AudioMixer::new(
            &input,
            output,
            stream_volumes,
            global_volume,
            start,
            end,
            debug!(audio_bit_rate),
        )?;
        if video.is_none() && audio.is_none() {
            return Ok(());
        }

        output.write_header()?;
        if start > 0.0 {
            let timestamp = (start * ffmpeg_next::ffi::AV_TIME_BASE as f64) as i64;
            input.seek(timestamp, ..timestamp)?;
        }

        let duration = input.duration() as f64 / ffmpeg_next::ffi::AV_TIME_BASE as f64;
        let export_duration = end.unwrap_or(duration) - start;

        for (stream, packet) in input.packets() {
            let id = stream.index();
            if Some(id) == self.main_video_stream {
                if let Some(video) = video.as_mut() {
                    video.packet(&packet, output).with_context(|| format!("Video stream {id} failed"))?;
                }
            } else if let Some(audio) = audio.as_mut() {
                audio.packet(id, &packet, output).with_context(|| format!("Audio stream {id} failed"))?;
            }

            if let Some(pts) = packet.pts() {
                if export_duration.is_finite() && export_duration > 0.0 {
                    let seconds = pts as f64 * f64::from(stream.time_base());

                    let fraction = ((seconds - start) / export_duration).clamp(0.0, 1.0);

                    percent_2_decimals.fetch_max((fraction * 10000.0) as u32, Ordering::Relaxed);
                }
            }
        }

        if let Some(video) = video.as_mut() {
            video.finish(output)?;
        }
        if let Some(audio) = audio.as_mut() {
            audio.finish(output)?;
        }
        output.write_trailer()?;

        Ok(())
    }
}

fn write_packets(
    encoder: &mut encoder::Encoder,
    stream_index: usize,
    output: &mut Output,
) -> Result<()> {
    let output_tb = output.stream(stream_index)
        .ok_or_else(|| anyhow!("Output stream missing"))?.time_base();
    let mut packet = Packet::empty();
    while encoder.receive_packet(&mut packet).is_ok() {
        packet.set_stream(stream_index);
        packet.rescale_ts(encoder.time_base(), output_tb);
        packet.set_position(-1);
        packet.write_interleaved(output)?;
        packet = Packet::empty();
    }
    Ok(())
}

fn use_global_header(output: &Output) -> bool {
    output.format().flags().contains(format::Flags::GLOBAL_HEADER)
}

struct VideoProcessor {
    decoder: decoder::Video,
    encoder: encoder::Video,
    output_index: usize,
    input_time_base: Rational,
    start: f64,
    end: Option<f64>,
}

impl VideoProcessor {
    fn new(
        stream: &Stream,
        output: &mut Output,
        start: f64,
        end: Option<f64>,
        bit_rate: Option<usize>,
    ) -> Result<Self> {
        let mut decoder = codec::context::Context::from_parameters(stream.parameters())?.decoder().video()?;
        decoder.set_packet_time_base(stream.time_base());

        let codec = encoder::find(stream.parameters().id()).ok_or_else(|| anyhow!("Video encoder unavailable"))?;
        let mut encoder = codec::context::Context::new_with_codec(codec).encoder().video()?;
        encoder.set_width(decoder.width());
        encoder.set_height(decoder.height());
        encoder.set_format(decoder.format());
        encoder.set_frame_rate(decoder.frame_rate());
        encoder.set_aspect_ratio(decoder.aspect_ratio());
        encoder.set_time_base(stream.time_base());
        if use_global_header(output) {
            encoder.set_flags(codec::Flags::GLOBAL_HEADER);
        }
        if let Some(bit_rate) = bit_rate {
            encoder.set_bit_rate(bit_rate);
        }
        let encoder = encoder.open_as(codec)?;
        let mut out = output.add_stream(codec)?;
        out.set_parameters(&encoder);
        out.set_time_base(encoder.time_base());
        let output_index = out.index();

        Ok(Self { decoder, encoder, output_index, input_time_base: stream.time_base(), start, end })
    }

    fn packet(&mut self, packet: &Packet, output: &mut Output) -> Result<()> {
        self.decoder.send_packet(packet)?;
        self.drain(output)
    }

    fn drain(&mut self, output: &mut Output) -> Result<()> {
        let mut frame = frame::Video::empty();
        while self.decoder.receive_frame(&mut frame).is_ok() {
            if let Some(pts) = frame.pts() {
                let seconds = pts as f64 * f64::from(self.input_time_base);
                if seconds >= self.start && self.end.is_none_or(|end| seconds < end) {
                    let offset = (self.start / f64::from(self.input_time_base)).round() as i64;
                    frame.set_pts(Some((pts - offset).rescale(self.input_time_base, self.encoder.time_base())));
                    frame.set_kind(ffmpeg_next::util::picture::Type::None);
                    self.encoder.send_frame(&frame)?;
                    write_packets(&mut self.encoder, self.output_index, output)?;
                }
            }
            frame = frame::Video::empty();
        }
        Ok(())
    }

    fn finish(&mut self, output: &mut Output) -> Result<()> {
        self.decoder.send_eof()?;
        self.drain(output)?;
        self.encoder.send_eof()?;
        write_packets(&mut self.encoder, self.output_index, output)
    }
}

struct AudioMixer {
    decoders: HashMap<usize, decoder::Audio>,
    graph: filter::Graph,
    encoder: encoder::Audio,
    output_index: usize,

    finished: bool,
}

impl AudioMixer {
    fn new(
        input: &Input,
        output: &mut Output,
        volumes: &HashMap<usize, f32>,
        global_volume: f32,
        start: f64,
        end: Option<f64>,
        bit_rate: Option<usize>,
    ) -> Result<Option<Self>> {
        let streams = input.streams()
            .filter(|s| s.parameters().medium() == media::Type::Audio && volumes.get(&s.index()).copied().unwrap_or(1.0) * global_volume != 0.0)
            .collect::<Vec<_>>();
        let Some(first) = streams.first() else { return Ok(None); };

        let codec = encoder::find(first.parameters().id()).ok_or_else(|| anyhow!("Audio encoder unavailable"))?;
        let first_decoder = codec::context::Context::from_parameters(first.parameters())?.decoder().audio()?;
        let mut encoder = codec::context::Context::new_with_codec(codec).encoder().audio()?;
        encoder.set_rate(first_decoder.rate() as i32);
        encoder.set_format(first_decoder.format());
        encoder.set_channel_layout(first_decoder.channel_layout());
        encoder.set_time_base((1, first_decoder.rate() as i32));
        if use_global_header(output) {
            encoder.set_flags(codec::Flags::GLOBAL_HEADER);
        }
        if let Some(bit_rate) = bit_rate {
            encoder.set_bit_rate(bit_rate);
        }
        let encoder = encoder.open_as(codec)?;

        let weights = streams.iter()
            .map(|s| (volumes.get(&s.index()).copied().unwrap_or(1.0) * global_volume).to_string())
            .collect::<Vec<_>>().join(" ");
        let mut graph = filter::Graph::new();
        graph.add(&filter::find("amix").unwrap(), "mix", &format!(
            "inputs={}:weights={weights}:normalize=0:duration=longest", streams.len()
        ))?;

        let mut decoders = HashMap::new();
        for (i, stream) in streams.iter().enumerate() {
            let id = stream.index();
            let mut decoder = codec::context::Context::from_parameters(stream.parameters())?.decoder().audio()?;
            decoder.set_packet_time_base(stream.time_base());
            let args = format!(
                "time_base={}:sample_rate={}:sample_fmt={}:channel_layout=0x{:x}",
                stream.time_base(), decoder.rate(), decoder.format().name(),
                decoder.channel_layout().bits(),
            );
            let name = format!("audio_{id}");
            graph.add(&filter::find("abuffer").unwrap(), &name, &args)?;
            graph.get(&name).unwrap().link(0, &mut graph.get("mix").unwrap(), i as _);
            decoders.insert(id, decoder);
        }

        let trim = match end {
            Some(end) => format!("start={start}:end={end}"),
            None => format!("start={start}"),
        };
        graph.add(&filter::find("atrim").unwrap(), "trim", &trim)?;
        graph.add(&filter::find("asetpts").unwrap(), "pts", &format!("expr=PTS-{start}/TB"))?;
        graph.add(&filter::find("abuffersink").unwrap(), "out", "")?;
        graph.get("mix").unwrap().link(0, &mut graph.get("trim").unwrap(), 0);
        graph.get("trim").unwrap().link(0, &mut graph.get("pts").unwrap(), 0);
        graph.get("pts").unwrap().link(0, &mut graph.get("out").unwrap(), 0);
        {
            let mut sink = graph.get("out").unwrap();
            sink.set_sample_rate(encoder.rate());
            sink.set_sample_format(encoder.format());
            sink.set_channel_layout(encoder.channel_layout());
        }
        graph.validate()?;
        if encoder.frame_size() > 0 {
            graph.get("out").unwrap().sink().set_frame_size(encoder.frame_size());
        }

        let mut out = output.add_stream(codec)?;
        out.set_parameters(&encoder);
        out.set_time_base(encoder.time_base());
        let output_index = out.index();
        Ok(Some(Self { decoders, graph, encoder, output_index, finished: false }))
    }

    fn packet(&mut self, id: usize, packet: &Packet, output: &mut Output) -> Result<()> {
        if self.finished {
            return Ok(());
        }
        let Some(decoder) = self.decoders.get_mut(&id) else { return Ok(()); };
        decoder.send_packet(packet)?;
        self.drain_decoder(id, output)
    }

    fn drain_decoder(&mut self, id: usize, output: &mut Output) -> Result<()> {
        let mut frame = frame::Audio::empty();
        while self.decoders.get_mut(&id).unwrap().receive_frame(&mut frame).is_ok() {
            match self.graph.get(&format!("audio_{id}")).unwrap().source().add(&frame) {
                Ok(()) => {}
                Err(ffmpeg_next::Error::Eof) => {
                    self.finished = true;
                    return Ok(());
                }
                Err(e) => return Err(e.into()),
            }
            self.drain_graph(output)?;
            frame = frame::Audio::empty();
        }
        Ok(())
    }

    fn drain_graph(&mut self, output: &mut Output) -> Result<()> {
        let time_base = self.graph.get("out").unwrap().sink().time_base();
        let mut frame = frame::Audio::empty();
        while self.graph.get("out").unwrap().sink().frame(&mut frame).is_ok() {
            if let Some(pts) = frame.pts() {
                frame.set_pts(Some(pts.rescale(time_base, self.encoder.time_base())));
            }
            self.encoder.send_frame(&frame)?;
            write_packets(&mut self.encoder, self.output_index, output)?;
            frame = frame::Audio::empty();
        }
        Ok(())
    }

    fn finish(&mut self, output: &mut Output) -> Result<()> {
        let ids: Vec<_> = self.decoders.keys().copied().collect();
        for id in ids {
            self.decoders.get_mut(&id).unwrap().send_eof()?;
            self.drain_decoder(id, output)?;
            self.graph.get(&format!("audio_{id}")).unwrap().source().flush()?;
        }
        self.drain_graph(output)?;
        self.encoder.send_eof()?;
        write_packets(&mut self.encoder, self.output_index, output)
    }
}
