use ffmpeg_next::format::context::Input;
use ffmpeg_next::format::context::Output;
use ffmpeg_next::decoder;
use ffmpeg_next::encoder;
use ffmpeg_next::filter;
use ffmpeg_next::media;
use ffmpeg_next::codec;
use ffmpeg_next::frame;
use ffmpeg_next::Stream;
use ffmpeg_next::Packet;
use ffmpeg_next::format::context::common::StreamIter;

use anyhow::anyhow;
use anyhow::Result;

use std::collections::HashMap;
use std::collections::HashSet;

/*pub struct ChunkInfo {
    chunk_start: u32,
    include: bool,
}

pub struct VideoChunk {
    info: ChunkInfo,
}

pub struct AudioChunk {
    info: ChunkInfo,
    volume: f32,
}

pub struct EditConfig {
    video_streams: HashMap<usize, Vec<VideoChunk>>,
    audio_streams: HashMap<usize, Vec<AudioChunk>>,

    max_bytes: Option<u128>,
}*/

pub struct EditConfig {
    pub main_video_stream: Option<usize>,

    pub trim_start: Option<f64>,
    pub trim_end: Option<f64>,

    max_bytes: Option<u128>,
}

impl EditConfig {
    pub fn new() -> Self {
        Self {
            main_video_stream: None,
            trim_start: None,
            trim_end: None,
            max_bytes: None,
        }
    }

    pub fn edit(
        &self,
        input: Input,
        output: &mut Output,

        stream_volumes: HashMap<usize, f32>,
        global_volume: f32,
    ) -> Result<()> {
        let video_processor = self.main_video_stream
                                .and_then(|id| input.stream(id)).as_ref()
                                .and_then(|stream| VideoProcessor::new(stream).ok());

        let audio_mixer = AudioMixer::new(
            input.streams(),
            &stream_volumes,
            global_volume
        ).ok();

        let trim_start = self.trim_start.unwrap_or(0.0);
        let trim_end = self.trim_end.unwrap_or(f64::MAX);

        if trim_start > 0.0 {
            let timestamp = (trim_start * 1_000_000.0) as i64;

            input.seek(timestamp, ..timestamp)?;
        }

        let finished = HashSet::new();
        let relevant_stream_count = 1 + input.streams().into_iter()
                                            .filter(|s| s.parameters().medium() == media::Type::Audio)
                                            .len();

                                            
        fn validate_pts(pts: Option<i64>, min: i64, max: i64) -> bool {
            let pts = match frame.pts() {
                None => return false,
                Some(pts) => pts,
            };

            if pts < min || max < pts {
                return false
            }

            return true
        }

        for (stream, packet) in input.packets() {
            let tb = stream.time_base();
            let trim_start_pts = (trim_start * tb.denominator() as f64 / tb.numerator() as f64).ceil() as i64;
            let trim_end_pts = (trim_end * tb.denominator() as f64 / tb.numerator() as f64).ceil() as i64;

            let packet = match stream.parameters().medium() {
                media::Type::Audio => {
                    
                }
                media::Type::Video => {
                    if Some(stream.id()) != self.main_video_stream {
                        continue
                    }

                    let frame = video_processor.decode(packet);
                    if validate_pts(frame.pts(), trim_start_pts, trim_end_pts) {
                        
                    }
                }
                _ => continue
            }
        }

        Ok(())
    }
}

struct VideoProcessor {
    decoder: decoder::Video,
    encoder: encoder::Video,
}

impl VideoProcessor {
    fn new(stream: &Stream) -> Result<Self> {
        let decoder = codec::context::Context::from_parameters(
            stream.parameters()
        )?.decoder().video()?;

        let codec = encoder::find(stream.parameters().id())
            .ok_or_else(|| anyhow!("no video encoder found"))?;

        let mut encoder = codec::context::Context::from_parameters(
            stream.parameters()
        )?.encoder().video()?;

        encoder.set_time_base(stream.time_base());

        let encoder = encoder.open_as(codec)?;

        Ok(Self {
            decoder,
            encoder,
        })
    }

    fn decode(&mut self, packet: Packet) -> Result<Vec<frame::Video>> {
        self.decoder.send_packet(&packet)?;

        let mut frames = Vec::new();
        let mut frame = frame::Video::empty();

        while let Ok(()) = self.decoder.receive_frame(&mut frame) {
            frames.push(frame);
            frame = frame::Video::empty();
        }

        Ok(frames)
    }

    fn encode(&mut self, frame: frame::Video) -> Result<Vec<Packet>> {
        self.encoder.send_frame(&frame)?;

        let mut packets = Vec::new();
        let mut packet = Packet::empty();

        while let Ok(()) = self.encoder.receive_packet(&mut packet) {
            packets.push(packet);
            packet = Packet::empty();
        }

        Ok(packets)
    }
}

struct AudioMixer {
    decoders: HashMap<usize, decoder::Audio>,
    graph: filter::Graph,
    encoder: encoder::Audio,
}

impl AudioMixer {
    pub fn new(
        streams: StreamIter<'_>,
        stream_volumes: &HashMap<usize, f32>,
        global_volume: f32,
    ) -> Result<Self> {
        let streams: Vec<_> = streams
            .filter(|s| s.parameters().medium() == media::Type::Audio)
            .collect();

        let first = streams.first()
            .ok_or_else(|| anyhow!("No audio streams"))?;

        let codec = encoder::find(first.parameters().id())
            .ok_or_else(|| anyhow!("no audio encoder found"))?;

        let mut encoder = codec::context::Context::from_parameters(
            first.parameters()
        )?.encoder().audio()?;

        let rate = encoder.rate() as i32;
        encoder.set_time_base((1, rate));

        let encoder = encoder.open_as(codec)?;

        let mut graph = filter::Graph::new();
        let mut decoders = HashMap::new();

        let weights = streams.iter()
            .map(|s| {
                let volume = stream_volumes
                    .get(&s.index())
                    .copied()
                    .unwrap_or(1.0);

                (volume * global_volume).to_string()
            })
            .collect::<Vec<_>>()
            .join(" ");

        graph.add(
            &filter::find("amix").unwrap(),
            "mixer",
            &format!(
                "inputs={}:weights={}:normalize=0",
                streams.len(),
                weights
            ),
        )?;

        for (i, stream) in streams.iter().enumerate() {
            let id = stream.index();

            let decoder = codec::context::Context::from_parameters(
                stream.parameters()
            )?.decoder().audio()?;

            let mut source = graph.add(
                &filter::find("abuffer").unwrap(),
                &format!("audio_{id}"),
                &format!(
                    "time_base={}:sample_rate={}:sample_fmt={}:channel_layout=0x{:x}",
                    stream.time_base(),
                    decoder.rate(),
                    decoder.format().name(),
                    decoder.channel_layout().bits(),
                ),
            )?;

            source.link(
                0,
                &mut graph.get("mixer").unwrap(),
                i as _,
            );

            decoders.insert(id, decoder);
        }

        let mut sink = graph.add(
            &filter::find("abuffersink").unwrap(),
            "out",
            "",
        )?;

        sink.set_sample_rate(encoder.rate());
        sink.set_sample_format(encoder.format());
        sink.set_channel_layout(encoder.channel_layout());

        graph.get("mixer").unwrap().link(0, &mut sink, 0);

        graph.validate()?;

        Ok(Self {
            decoders,
            graph,
            encoder,
        })
    }
}