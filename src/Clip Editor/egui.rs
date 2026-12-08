use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicU32, AtomicU8, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use eframe;
use eframe::egui;
use tokio::sync::mpsc;
use tokio::sync::watch;

use crate::debug;
use crate::edit::EditConfig;
use crate::playback::{MediaInfo, PlaybackCommand, PlaybackManager, PlaybackState};
use crate::wgpu::VideoTexture;
use crate::wgpu::VideoTextureHandle;

struct Media {
    video_textures: Vec<(usize, VideoTextureHandle)>,
    cmd_sender: mpsc::UnboundedSender<PlaybackCommand>,
    playback_state: watch::Receiver<PlaybackState>,
    media_info: MediaInfo,
    edit_config: EditConfig,
    stream_volumes: HashMap<usize, f32>,
    stream_muted: HashMap<usize, bool>,
}

struct ProgressBar {
    title: String,
    percent_2_decimals: Arc<AtomicU32>,
    done: Arc<AtomicU8>,
    finished_at: Option<Instant>,
}

pub struct GUI {
    render_state: egui_wgpu::RenderState,

    global_volume: f32,
    global_muted: bool,

    media: Option<Media>,

    playing: bool,
    seek_seconds: f64,
    previous_playback_seconds: f64,
    duration_seconds: f64,
    timeline_seeking: bool,

    export_byte_text: String,

    progress_bars: Vec<ProgressBar>,
}

impl GUI {
    pub fn new(
        cc: &eframe::CreationContext<'_>,
    ) -> Self {
        let render_state = cc.wgpu_render_state.as_ref().and_then(|rs| Some(rs.clone())).unwrap();

        Self {
            render_state,
            global_volume: 1.,
            global_muted: false,
            media: None,
            playing: false,
            seek_seconds: 0.,
            previous_playback_seconds: 0.,
            duration_seconds: 0.,
            timeline_seeking: false,
            export_byte_text: String::new(),
            progress_bars: Vec::new(),
        }
    }
}

impl eframe::App for GUI {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        ctx.input(|input| {
            if let Some(path) = input.raw.dropped_files.last()
                                        .and_then(|file| file.path.as_ref())
                                        .and_then(|path| path.to_str()) {
                self.open_file(ctx, path);
            }
        });

        if let Some(media) = &mut self.media {
            let position = media.playback_state
                .borrow()
                .position()
                .as_secs_f64();

            let trim_end = media.edit_config.trim_end.unwrap_or(self.duration_seconds);

            let crossed_trim_end =
                self.previous_playback_seconds < trim_end
                && position >= trim_end;

            let reached_video_end =
                self.previous_playback_seconds < self.duration_seconds
                && position >= self.duration_seconds;

            if crossed_trim_end || reached_video_end {
                self.playing = false;
                let _ = media.cmd_sender.send(
                    PlaybackCommand::Pause,
                );
                let trim_start = media.edit_config.trim_start.unwrap_or(0.);
                self.previous_playback_seconds = trim_start;
                let _ = media.cmd_sender.send(
                    PlaybackCommand::Seek(
                        Duration::from_secs_f64(trim_start),
                    )
                );
            } else {
                self.previous_playback_seconds = position;

                if self.playing {
                    let next_boundary = if position < trim_end {
                        trim_end
                    } else {
                        self.duration_seconds
                    };

                    let remaining = (next_boundary - position).max(0.0);

                    ctx.request_repaint_after(
                        Duration::from_secs_f64(remaining) // schedule repaint for the case that trim_end is at EOF 
                    );
                }
            }
        }

        egui::TopBottomPanel::top("toolbar").show(ctx, |ui| {
            ui.horizontal(|ui| {
                if ui.button("Open File").clicked() {
                    if let Some(path) = rfd::FileDialog::new().pick_file() {
                        if let Some(path) = path.to_str() {
                            self.open_file(ctx, path);
                        }
                    }
                }

                ui.with_layout(
                    egui::Layout::right_to_left(egui::Align::Center),
                    |ui| {
                        if let Some(media) = self.media.as_mut() {
                            if ui.button("Export").clicked() {
                                let percent_2_decimals = Arc::new(AtomicU32::new(0));
                                let done = Arc::new(AtomicU8 ::new(2)); // 0 -> error, 1 -> success, else -> nothing
                                let progress_bar = ProgressBar {
                                    title: "Export".to_string(),
                                    percent_2_decimals: percent_2_decimals.clone(),
                                    done: done.clone(),
                                    finished_at: None,
                                };

                                self.progress_bars.push(progress_bar);

                                let edit_config = media.edit_config.clone();
                                let media_path = media.media_info.path.clone();
                                let global_volume = if !self.global_muted {self.global_volume} else {0.};
                                let stream_volumes = media.stream_volumes.iter()
                                    .map(|(&key, &value)| {
                                        let multiplier = if media.stream_muted.get(&key).copied().unwrap_or(false) {
                                            0.0
                                        } else {
                                            1.0
                                        };
                                        (key, value * multiplier)
                                    }).collect::<HashMap<_, _>>();

                                thread::spawn(move || {
                                    if let Some(path) = rfd::FileDialog::new()
                                        .set_title("Export Video")
                                        .set_file_name("export.mp4")
                                        .add_filter("MP4 Video", &["mp4"])
                                        .save_file()
                                    {
                                        if let Ok(mut output) = ffmpeg_next::format::output(&path){
                                            if let Ok(mut input) = ffmpeg_next::format::input(&media_path) {
                                                if let Err(e) = edit_config.edit(
                                                    &mut input,
                                                    &mut output,
                                                    &stream_volumes,
                                                    global_volume,
                                                    percent_2_decimals,
                                                ) {
                                                    eprintln!("Export failed: {e:#}");
                                                }
                                            }
                                        }
                                        done.store(1, Ordering::Relaxed);
                                        debug!(path);
                                    } else {
                                        done.store(0, Ordering::Relaxed);
                                    }
                                });
                            }

                            let invalid = !self.export_byte_text.trim().is_empty() && media.edit_config.target_bytes.is_none();

                            let response = egui::Frame::new()
                                .stroke(if invalid {
                                    egui::Stroke::new(1.5_f32, egui::Color32::RED)
                                } else {
                                    egui::Stroke::NONE
                                })
                                .corner_radius(4.0)
                                .show(ui, |ui| {
                                    ui.add(
                                        egui::TextEdit::singleline(&mut self.export_byte_text)
                                            .hint_text("e.g. 20 MB")
                                            .desired_width(80.0)
                                            .frame(false),
                                    )
                                })
                                .inner;
                            ui.label("Targeted File Size:");

                            if response.changed() {
                                media.edit_config.target_bytes = |input: &str| -> Option<u128> {
                                    let input = input.trim();
                                    let split = input
                                        .find(|c: char| !c.is_ascii_digit())
                                        .unwrap_or(input.len());

                                    let number: u128 = input[..split].parse().ok()?;
                                    let unit = input[split..].trim().to_ascii_lowercase();

                                    let multiplier = match unit.as_str() {
                                        "" | "b" | "byte" | "bytes" => 1,
                                        "kb" => 1_000,
                                        "mb" => 1_000_000,
                                        "gb" => 1_000_000_000,
                                        _ => return None,
                                    };

                                    number.checked_mul(multiplier)
                                }(&self.export_byte_text);
                                debug!(media.edit_config.target_bytes);
                            }
                        }

                        self.progress_bars.retain_mut(|bar| {
                            match bar.done.load(Ordering::Relaxed) {
                                0 | 1 => {
                                    let finished_at = bar.finished_at.get_or_insert_with(Instant::now);

                                    finished_at.elapsed() < Duration::from_secs(3)
                                }
                                _ => true,
                            }
                        });

                        for bar in &self.progress_bars {
                            let percent_2_decimals = bar.percent_2_decimals.load(Ordering::Relaxed);
                            let done = bar.done.load(Ordering::Relaxed);

                            match done {
                                0 => {
                                    ui.colored_label(egui::Color32::RED, "Failed");
                                }
                                1 => {
                                    ui.colored_label(egui::Color32::GREEN, "Done");
                                }
                                _ => {
                                    ui.add(
                                        egui::ProgressBar::new(percent_2_decimals as f32 / 10000.0)
                                            .desired_width(100.0)
                                            .desired_height(14.0)
                                            .show_percentage()
                                            .animate(true),
                                    );
                                }
                            }

                            ui.label(&bar.title);
                            ui.separator();
                        }
                        
                        if !self.progress_bars.is_empty() {
                            ctx.request_repaint_after(Duration::from_millis(50));
                        }
                    }
                );
            });
        });

        egui::TopBottomPanel::bottom("timeline")
            .resizable(true)
            .default_height(220.0)
            .min_height(80.0)
            .show(ctx, |ui| {
                ui.heading("Timeline");
                ui.separator();

                let duration = self.duration_seconds;

                let Some(media) = &mut self.media else {
                    return;
                };

                if !duration.is_finite() || duration <= 0.0 {
                    return;
                }

                let info = &media.media_info;
                let edit_config = &mut media.edit_config;

                egui::ScrollArea::vertical().show(ui, |ui| {
                    // Dynamic layout dimensions
                    let spacing = ui.spacing().item_spacing;
                    let row_height = ui.spacing().interact_size.y;
                    let available_width = ui.available_width();

                    let info_width = available_width * 0.25;
                    let video_height = row_height * 2.0 + spacing.y;
                    let audio_height = row_height * 3.0 + spacing.y * 2.0;
                    let ruler_height = row_height * 2.0;

                    if available_width - info_width <= spacing.x * 4.0 {
                        return;
                    }

                    // Allocate a row and split it into information and timeline.
                    let allocate_row = |ui: &mut egui::Ui, height: f32| {
                        let (rect, _) = ui.allocate_exact_size(
                            egui::vec2(available_width, height),
                            egui::Sense::hover(),
                        );

                        let info_rect = egui::Rect::from_min_max(
                            rect.min,
                            egui::pos2(
                                rect.left() + info_width,
                                rect.bottom(),
                            ),
                        );

                        let timeline_rect = egui::Rect::from_min_max(
                            egui::pos2(
                                info_rect.right() + spacing.x * 2.0,
                                rect.top(),
                            ),
                            egui::pos2(
                                rect.right() - spacing.x,
                                rect.bottom(),
                            ),
                        );

                        (info_rect, timeline_rect)
                    };

                    // Convert between timestamps and screen positions.
                    let time_to_x = |time: f64, rect: egui::Rect| {
                        rect.left()
                            + (time / duration) as f32 * rect.width()
                    };

                    let x_to_time = |x: f32, rect: egui::Rect| {
                        ((x - rect.left()) / rect.width())
                            .clamp(0.0, 1.0) as f64 * duration
                    };

                    // ===========================
                    // Time ruler and trim handles
                    // ===========================

                    let (info_rect, ruler_rect) =
                        allocate_row(ui, ruler_height);

                    let seek_rect = egui::Rect::from_min_max(
                        ruler_rect.min,
                        egui::pos2(ruler_rect.right(), ruler_rect.center().y),
                    );

                    let trim_rect = egui::Rect::from_min_max(
                        egui::pos2(ruler_rect.left(), ruler_rect.center().y),
                        ruler_rect.max,
                    );

                    let response = ui.interact(
                        seek_rect,
                        ui.id().with("timeline_seek"),
                        egui::Sense::click_and_drag(),
                    )
                    .on_hover_cursor(egui::CursorIcon::PointingHand);

                    if response.clicked()
                        || response.dragged()
                        || response.drag_stopped()
                    {
                        if let Some(pos) = response.interact_pointer_pos() {
                            self.seek_seconds = x_to_time(pos.x, seek_rect);
                        }
                    }

                    self.timeline_seeking =
                        response.dragged()
                        || response.drag_stopped()
                        || response.clicked();

                    if response.clicked() || response.drag_stopped() {
                        self.previous_playback_seconds = self.seek_seconds;
                        let _ = media.cmd_sender.send(
                            PlaybackCommand::Seek(
                                Duration::from_secs_f64(self.seek_seconds),
                            )
                        );
                    }

                    let mut trim_start = edit_config.trim_start
                        .unwrap_or(0.0)
                        .clamp(0.0, duration);

                    let mut trim_end = edit_config.trim_end
                        .unwrap_or(duration)
                        .clamp(trim_start, duration);

                    for is_start in [true, false] {
                        let time = if is_start {
                            trim_start
                        } else {
                            trim_end
                        };

                        let x = time_to_x(time, ruler_rect);

                        let handle_rect = egui::Rect::from_center_size(
                            egui::pos2(x, trim_rect.center().y),
                            egui::vec2(
                                row_height * 0.75,
                                trim_rect.height(),
                            ),
                        );

                        let response = ui.interact(
                            handle_rect,
                            ui.id().with(("trim_handle", is_start)),
                            egui::Sense::drag(),
                        )
                        .on_hover_cursor(
                            egui::CursorIcon::ResizeHorizontal
                        );

                        if response.dragged() {
                            if let Some(pos) = response.interact_pointer_pos() {
                                let time = x_to_time(pos.x, ruler_rect);
                                let min_duration = 0.1_f64.min(duration);

                                if is_start {
                                    trim_start = time.clamp(
                                        0.0,
                                        (trim_end - min_duration).max(0.0),
                                    );

                                    edit_config.trim_start =
                                        (trim_start > 0.0)
                                            .then_some(trim_start);
                                } else {
                                    trim_end = time.clamp(
                                        (trim_start + min_duration)
                                            .min(duration),
                                        duration,
                                    );

                                    edit_config.trim_end =
                                        (trim_end < duration)
                                            .then_some(trim_end);
                                }
                            }
                        }
                    }

                    // Duration information
                    let mut info_ui = ui.new_child(
                        egui::UiBuilder::new()
                            .id_salt("ruler_info")
                            .max_rect(info_rect)
                            .layout(egui::Layout::top_down(
                                egui::Align::Min,
                            )),
                    );

                    info_ui.set_clip_rect(
                        ui.clip_rect().intersect(info_rect)
                    );

                    info_ui.strong("Duration");
                    info_ui.label(format!(
                        "{:.2}s / {:.2}s",
                        trim_end - trim_start,
                        duration,
                    ));

                    // Draw time ruler
                    let painter = ui.painter();

                    let marker_count = (
                        ruler_rect.width() / (row_height * 4.0)
                    ).floor().max(1.0) as usize;

                    for i in 0..=marker_count {
                        let time =
                            duration * i as f64 / marker_count as f64;

                        let x = time_to_x(time, ruler_rect);

                        let align = if i == 0 {
                            egui::Align2::LEFT_TOP
                        } else if i == marker_count {
                            egui::Align2::RIGHT_TOP
                        } else {
                            egui::Align2::CENTER_TOP
                        };

                        painter.text(
                            egui::pos2(x, ruler_rect.top()),
                            align,
                            format!("{time:.1}s"),
                            egui::TextStyle::Small.resolve(ui.style()),
                            ui.visuals().weak_text_color(),
                        );

                        painter.line_segment(
                            [
                                egui::pos2(x, ruler_rect.center().y),
                                egui::pos2(x, ruler_rect.bottom()),
                            ],
                            ui.visuals().widgets.noninteractive.bg_stroke,
                        );
                    }

                    // Draw trim handles
                    for time in [trim_start, trim_end] {
                        let x = time_to_x(time, ruler_rect);

                        let handle = egui::Rect::from_center_size(
                            egui::pos2(x, trim_rect.center().y),
                            egui::vec2(
                                row_height * 0.5,
                                trim_rect.height(),
                            ),
                        );

                        painter.rect_filled(
                            handle,
                            2.0,
                            egui::Color32::GOLD,
                        );
                    }

                    ui.separator();

                    // ===========================
                    // Reusable track drawing
                    // ===========================

                    let draw_track = |
                        ui: &egui::Ui,
                        rect: egui::Rect,
                        color: egui::Color32,
                    | {
                        let rect = rect.shrink2(
                            egui::vec2(0.0, spacing.y)
                        );

                        let painter = ui.painter();

                        let start = time_to_x(trim_start, rect);
                        let end = time_to_x(trim_end, rect);

                        // Full track
                        painter.rect_filled(
                            rect,
                            4.0,
                            color.gamma_multiply(0.25),
                        );

                        // Retained portion
                        let retained_rect = egui::Rect::from_min_max(
                            egui::pos2(start, rect.top()),
                            egui::pos2(end, rect.bottom()),
                        );

                        painter.rect_filled(
                            retained_rect,
                            2.0,
                            color,
                        );

                        // Trim boundaries
                        for x in [start, end] {
                            painter.line_segment(
                                [
                                    egui::pos2(x, rect.top()),
                                    egui::pos2(x, rect.bottom()),
                                ],
                                egui::Stroke::new(
                                    2.0_f32,
                                    egui::Color32::GOLD,
                                ),
                            );
                        }
                    };

                    // ===========================
                    // Video tracks
                    // ===========================

                    for (id, _, _) in &info.video_streams {
                        let title = info.stream_metadata
                            .get(id)
                            .and_then(|metadata| metadata.get("title"))
                            .map(String::as_str)
                            .unwrap_or("Untitled");

                        let (info_rect, track_rect) =
                            allocate_row(ui, video_height);

                        let mut track_ui = ui.new_child(
                            egui::UiBuilder::new()
                                .id_salt(("video_track", id))
                                .max_rect(info_rect)
                                .layout(egui::Layout::top_down(
                                    egui::Align::Min,
                                )),
                        );

                        track_ui.set_clip_rect(
                            ui.clip_rect().intersect(info_rect)
                        );

                        track_ui.horizontal(|ui| {
                            ui.label("🎬");
                            ui.strong(format!("Video #{id}"));
                        });

                        track_ui.add(
                            egui::Label::new(title).truncate()
                        );

                        draw_track(
                            ui,
                            track_rect,
                            egui::Color32::from_rgb(65, 105, 155),
                        );

                        ui.separator();
                    }

                    // ===========================
                    // Audio tracks
                    // ===========================

                    for (id, _, _, rate) in &info.audio_streams {
                        let title = info.stream_metadata
                            .get(id)
                            .and_then(|metadata| metadata.get("title"))
                            .map(String::as_str)
                            .unwrap_or("Untitled");

                        let (info_rect, track_rect) =
                            allocate_row(ui, audio_height);

                        let mut track_ui = ui.new_child(
                            egui::UiBuilder::new()
                                .id_salt(("audio_track", id))
                                .max_rect(info_rect)
                                .layout(egui::Layout::top_down(
                                    egui::Align::Min,
                                )),
                        );

                        track_ui.set_clip_rect(
                            ui.clip_rect().intersect(info_rect)
                        );

                        track_ui.horizontal(|ui| {
                            ui.label("🔈");
                            ui.strong(format!("Audio #{id}"));
                            ui.label(format!("({rate} Hz)"));
                        });

                        track_ui.add(
                            egui::Label::new(title).truncate()
                        );

                        track_ui.horizontal(|ui| {
                            // Mute button
                            let muted = media.stream_muted
                                .entry(*id)
                                .or_insert(false);

                            if ui.button(
                                if *muted { "🔇" } else { "🔊" }
                            ).clicked() {
                                *muted = !*muted;

                                let _ = media.cmd_sender.send(
                                    PlaybackCommand::MuteStream(
                                        *id,
                                        *muted,
                                    )
                                );
                            }

                            // Volume slider
                            let volume = media.stream_volumes
                                .entry(*id)
                                .or_insert(1.0);

                            ui.spacing_mut().slider_width =
                                ui.available_width() * 0.6;

                            let response = ui.add(
                                egui::Slider::new(volume, 0.0..=10.0)
                                    .logarithmic(true)
                                    .smallest_positive(0.01)
                                    .fixed_decimals(2),
                            );

                            if response.changed() {
                                let _ = media.cmd_sender.send(
                                    PlaybackCommand::SetStreamVolume(
                                        *id,
                                        *volume,
                                    )
                                );
                            }
                        });

                        draw_track(
                            ui,
                            track_rect,
                            egui::Color32::from_rgb(45, 135, 95),
                        );

                        ui.separator();
                    }
                    let playhead_x = time_to_x(
                        self.seek_seconds.clamp(0.0, duration),
                        ruler_rect,
                    );

                    let painter = ui.painter();
                    let color = egui::Color32::RED;

                    // Continuous red line across all tracks.
                    painter.line_segment(
                        [
                            egui::pos2(playhead_x, seek_rect.bottom()),
                            egui::pos2(playhead_x, ui.min_rect().bottom()),
                        ],
                        egui::Stroke::new(2.0_f32, color),
                    );

                    // Playhead marker.
                    let marker_width = row_height * 0.3;

                    painter.add(egui::Shape::convex_polygon(
                        vec![
                            egui::pos2(playhead_x - marker_width, seek_rect.top()),
                            egui::pos2(playhead_x + marker_width, seek_rect.top()),
                            egui::pos2(playhead_x + marker_width, seek_rect.center().y),
                            egui::pos2(playhead_x, seek_rect.bottom()),
                            egui::pos2(playhead_x - marker_width, seek_rect.center().y),
                        ],
                        color,
                        egui::Stroke::NONE,
                    ));
                });
            });

        egui::TopBottomPanel::bottom("controls")
            .resizable(false)
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    let volume_width = 260.0;
                    let spacing = ui.spacing().item_spacing.x;

                    if ui.button(if self.playing { "⏸" } else { "▶" }).clicked() {
                        self.playing = !self.playing;

                        if let Some(media) = &self.media {
                            let _ = media.cmd_sender.send(if self.playing {
                                PlaybackCommand::Play
                            } else {
                                PlaybackCommand::Pause
                            });
                        }
                    }

                    fn format_time(seconds: f64) -> String {
                        let total = seconds as u64;
                        let millis = (seconds.fract() * 1000.0) as u64;

                        format!(
                            "{:02}:{:02}:{:02}:{:03}",
                            total / 3600,
                            (total / 60) % 60,
                            total % 60,
                            millis,
                        )
                    }

                    let time_text = format!(
                        "{} / {}",
                        format_time(self.seek_seconds),
                        format_time(self.duration_seconds),
                    );

                    let label_width = ui.fonts(|fonts| {
                        fonts.layout_no_wrap(
                            time_text.clone(),
                            egui::TextStyle::Body.resolve(ui.style()),
                            ui.visuals().text_color(),
                        ).size().x
                    });

                    let slider_width = (
                        ui.available_width()
                            - label_width
                            - volume_width
                            - spacing * 3.0
                    )
                        .max(0.0);

                    let response = ui.scope(|ui| {
                        ui.spacing_mut().slider_width = slider_width;

                        ui.add(
                            egui::Slider::new(
                                &mut self.seek_seconds,
                                0.0..=self.duration_seconds.max(0.0),
                            )
                                .smart_aim(false)
                                .step_by(0.01)
                                .show_value(false),
                        )
                    }).inner;

                    if !self.timeline_seeking
                        && !response.dragged()
                        && !response.drag_stopped()
                        && !response.changed()
                    {
                        if let Some(media) = &self.media {
                            self.seek_seconds = media.playback_state.borrow().position().as_secs_f64();
                        }
                    }

                    if response.drag_stopped()
                        || (response.changed() && response.clicked() && !response.dragged())
                    {
                        if let Some(media) = &self.media {
                            self.previous_playback_seconds = self.seek_seconds;
                            let _ = media.cmd_sender.send(PlaybackCommand::Seek(
                                Duration::from_secs_f64(self.seek_seconds),
                            ));
                        }
                    }

                    ui.label(time_text);

                    ui.allocate_ui_with_layout(
                        egui::vec2(volume_width, ui.spacing().interact_size.y),
                        egui::Layout::right_to_left(egui::Align::Center),
                        |ui| {
                            if ui
                                .button(if self.global_muted { "🔇" } else { "🔊" })
                                .clicked()
                            {
                                self.global_muted = !self.global_muted;

                                if let Some(media) = &self.media {
                                    let _ = media.cmd_sender.send(PlaybackCommand::MuteGlobal(
                                        self.global_muted,
                                    ));
                                }
                            }

                            ui.spacing_mut().slider_width = 110.0;

                            let volume_response = ui.add(
                                egui::Slider::new(&mut self.global_volume, 0.0..=10.0)
                                    .logarithmic(true)
                                    .smallest_positive(0.01)
                                    .fixed_decimals(2),
                            );
                            ui.label("Volume");

                            if volume_response.changed() {
                                if let Some(media) = &self.media {
                                    let _ = media.cmd_sender.send(PlaybackCommand::SetGlobalVolume(
                                        self.global_volume,
                                    ));
                                }
                            }
                        },
                    );
                });
            });

        egui::CentralPanel::default().show(ctx, |ui| {
            let media = match &mut self.media {
                None => return,
                Some(media) => media,
            };

            let available = ui.available_size();
            let count = media.video_textures.len();

            if count == 0 {
                return;
            }

            let columns = (count as f32).sqrt().ceil() as usize;
            let rows = count.div_ceil(columns);

            let spacing = ui.spacing().item_spacing;
            let width = (available.x - spacing.x * (columns - 1) as f32) / columns as f32;
            let height = (available.y - spacing.y * (rows - 1) as f32) / rows as f32;

            egui::Grid::new("video_grid")
                .spacing(egui::vec2(8.0, 8.0))
                .show(ui, |ui| {
                    for (i, (id, texture_handle)) in media.video_textures.iter().enumerate() {

                        let border_color = if media.edit_config.main_video_stream == Some(*id) {
                            egui::Color32::RED
                        } else {
                            egui::Color32::TRANSPARENT
                        };

                        egui::Frame::new()
                            .inner_margin(4)
                            .stroke(egui::Stroke::new(2.0_f32, border_color))
                            .show(ui, |ui| {
                                let size = egui::vec2(width - 12.0, height - 12.0);

                                if size.min_elem() <= 0. {
                                    return;
                                }

                                let response = ui.add(
                                    egui::Image::new((
                                        texture_handle.id,
                                        egui::vec2(width - 12.0, height - 12.0),
                                    ))
                                    .fit_to_exact_size(
                                        egui::vec2(width - 12.0, height - 12.0)
                                    )
                                    .maintain_aspect_ratio(true)
                                    .sense(egui::Sense::click()),
                                );

                                if response.clicked() {
                                    if media.edit_config.main_video_stream != Some(*id) {
                                        media.edit_config.main_video_stream = Some(*id);
                                    } else {
                                        media.edit_config.main_video_stream = None;
                                    }
                                }
                            });

                        if (i + 1) % columns == 0 {
                            ui.end_row();
                        }
                    }
                });
        });
    }
}

impl GUI {
    fn open_file(&mut self, ctx: &egui::Context, path: &str) {
        debug!(path);
        let (tx, rx) = mpsc::unbounded_channel();
        if let Ok(playback_manager) = PlaybackManager::new(
            path,
            rx,
        ) {
            if let Some(media) = &self.media {
                let _ = media.cmd_sender.send(PlaybackCommand::Close);
            }
            self.playing = false;
            self.seek_seconds = 0.;
            self.duration_seconds = playback_manager.info.duration.as_secs_f64();

            let textures = playback_manager.info.video_streams
                .iter()
                .map(|(i, _, _)|
                    (*i,
                    VideoTexture::new(
                        &self.render_state,
                        self.render_state.queue.clone(),
                        ctx.clone(),
                    ))
                )
                .collect::<Vec<_>>();

            let video_textures = textures
                .iter()
                .map(|(i, vt)| (*i, vt.handle()))
                .collect::<Vec<_>>();

            debug!(video_textures.len());

            self.media = Some(Media {
                video_textures,
                cmd_sender: tx,
                playback_state: playback_manager.receive_playback_state.clone(),
                media_info: playback_manager.info.clone(),
                edit_config: EditConfig::new(),
                stream_volumes: HashMap::new(),
                stream_muted: HashMap::new(),
            });

            tokio::spawn(async move {
                playback_manager.start(textures).await;
            });
        }
    }
}