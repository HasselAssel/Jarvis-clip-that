use std::{fs, thread};
use std::io::Cursor;
use std::path::PathBuf;
use std::sync::Arc;

use clap::Parser;
use rodio::{Decoder, DeviceSinkBuilder, Player};

use crate::config::AppConfig;
use crate::key_listener::KeyListener;
use crate::recorders::factory::{Factory, FactoryCommands, FactoryResponse};
use crate::action::{Action, ActionDispatcher};
#[cfg(target_os = "linux")]
use crate::recorders::linux::test::test;
#[cfg(target_os = "windows")]
use crate::recorders::windows::wasapi::process_watcher::WasApiProcessWatcher;
use crate::save::Saver;

mod recorders;
#[path = "../macros.rs"]
mod macros;
mod save;
mod key_listener;
mod config;
mod timing;
mod action;


#[derive(Parser)]
struct Args {
    #[arg(long, default_value = "config/config.toml")]
    config: PathBuf,
}

fn main() {
    ffmpeg_next::init().unwrap_or_else(|e| panic!("ffmpeg_next init failed: {e}"));

    println!("Welcome to Jarvis Clip That");

    let args = Args::parse();

    let app_config = AppConfig::load(&args.config).expect(&format!("Invalid config, check {:?}", args.config));

    println!(
        "Press {} to clip the last {} seconds!",
        app_config.keybinds.save_clip.iter()
            .map(|keys| format!("({})",
                                keys.iter()
                                    .map(|key| format!("{key:?}"))
                                    .collect::<Vec<_>>()
                                    .join(" + ")
            ))
            .collect::<Vec<_>>()
            .join(" or "),
        app_config.retention_secs
    );

    println!("View your saved clips in \"{}\"", app_config.output_dir);

    println!();

    let (cmd_send, cmd_recv) = crossbeam_channel::unbounded();
    let (resp_send, resp_recv) = crossbeam_channel::unbounded();

    let factory = Factory::new(app_config.retention_secs, cmd_recv, resp_send);
    thread::spawn(move || {
        factory.start();
    });

    for recorder_config in app_config.recorders {
        cmd_send.send(FactoryCommands::AddRecorder(recorder_config)).unwrap();
    }

    let mut key_listener = KeyListener::new();

    let mut saver = Saver::new(app_config.output_dir).unwrap();

    let keys = app_config.keybinds.save_clip
        .iter()
        .map(|keys| keys.iter().cloned().collect())
        .collect();

    let save_sound = app_config.keybinds.save_clip_sound_file
        .and_then(|file| fs::read(file).ok())
        .map(|buffer|
            Some((
                Arc::from(buffer),
                app_config.keybinds.save_clip_sound_volume.unwrap_or(1.)
            ))
    );

    let (action_dispatcher, action_receiver) = ActionDispatcher::new();

    key_listener.register_shortcut(keys, move || {
        action_dispatcher.dispatch(Action::SaveClip);
    });

    thread::spawn(move || {
        key_listener.start();
    });

    #[cfg(target_os = "windows")]
    if let Some((codec, include_tree)) = app_config.windows_watch_processes {
        let cmd_send_clone = cmd_send.clone();
        thread::spawn(move || {
            let watcher = WasApiProcessWatcher::new(codec, include_tree, cmd_send_clone).expect("Can't create watcher");
            watcher.start().expect("Watcher Panicked");
        });
    }

    thread::spawn(move || {
        while let Ok(response) = resp_recv.recv() {
            match response {
                FactoryResponse::Save(save) => {
                    match saver.save(save) {
                        Ok(path) => {
                            if let Some((save_sound_buffer, save_sound_volume)) = save_sound.clone() {
                                thread::spawn(move || {
                                    let source = Decoder::new(Cursor::new(save_sound_buffer))?;
                                    let mut stream = DeviceSinkBuilder::open_default_sink()?;
                                    stream.log_on_drop(false);
                                    let player = Player::connect_new(stream.mixer());
                                    player.append(source);
                                    player.set_volume(save_sound_volume);
                                    player.sleep_until_end();
                                    Ok::<(), anyhow::Error>(())
                                });
                            }

                            println!("Saved clip to {:?}", path);
                        }
                        Err(err) => {
                            debug!(err);
                        }
                    }
                }
            }
        }
    });

    while let Ok(action) = action_receiver.recv() {
        match action {
            Action::SaveClip => {
                cmd_send.send(FactoryCommands::Save).unwrap();
            }
        }
    }
}
