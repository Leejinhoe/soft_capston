import 'dart:js_interop';

@JS('fairytaleSpeak')
external JSPromise<JSBoolean> _speak(JSString text);

@JS('fairytaleStopSpeaking')
external void stopLocalNarration();

Future<bool> speakLocally(String text) async {
  try {
    return (await _speak(text.toJS).toDart).toDart;
  } catch (_) {
    return false;
  }
}
