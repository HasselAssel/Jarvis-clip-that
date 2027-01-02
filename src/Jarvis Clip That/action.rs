use std::sync::mpsc;
use std::sync::mpsc::Receiver;
use std::sync::mpsc::Sender;

pub enum Action {
    SaveClip,
}

#[derive(Clone)]
pub struct ActionDispatcher {
    tx: Sender<Action>,
}

impl ActionDispatcher {
    pub fn new() -> (Self, Receiver<Action>) {
        let (tx, rx) = mpsc::channel();

        (Self { tx }, rx)
    }

    pub fn dispatch(
        &self,
        action: Action,
    ) -> Result<(), mpsc::SendError<Action>> {
        self.tx.send(action)
    }
}