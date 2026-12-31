import 'dart:convert';

class SseDelta {
  const SseDelta({this.text = '', this.done = false, this.error});

  final String text;
  final bool done;
  final String? error;
}

class SseParser {
  String _buffer = '';
  final List<String> _dataLines = [];

  List<SseDelta> add(String chunk) {
    _buffer += chunk;
    final updates = <SseDelta>[];
    var newline = _buffer.indexOf('\n');
    while (newline >= 0) {
      var line = _buffer.substring(0, newline);
      _buffer = _buffer.substring(newline + 1);
      if (line.endsWith('\r')) line = line.substring(0, line.length - 1);
      if (line.isEmpty) {
        _finishEvent(updates);
      } else if (line.startsWith('data:')) {
        var data = line.substring(5);
        if (data.startsWith(' ')) data = data.substring(1);
        _dataLines.add(data);
      }
      newline = _buffer.indexOf('\n');
    }
    return updates;
  }

  List<SseDelta> finish() {
    final updates = <SseDelta>[];
    if (_buffer.isNotEmpty) {
      var line = _buffer;
      if (line.endsWith('\r')) line = line.substring(0, line.length - 1);
      if (line.startsWith('data:')) {
        var data = line.substring(5);
        if (data.startsWith(' ')) data = data.substring(1);
        _dataLines.add(data);
      }
      _buffer = '';
    }
    _finishEvent(updates);
    return updates;
  }

  void _finishEvent(List<SseDelta> updates) {
    if (_dataLines.isEmpty) return;
    final data = _dataLines.join('\n');
    _dataLines.clear();
    updates.add(parseSseEvent(data));
  }
}

SseDelta parseSseEvent(String data) {
  if (data.trim() == '[DONE]') return const SseDelta(done: true);

  try {
    final payload = jsonDecode(data);
    if (payload is! Map) return const SseDelta();
    final error = payload['error'];
    if (error != null) {
      final message = error is Map ? error['message']?.toString() : error.toString();
      return SseDelta(done: true, error: message ?? 'Wilo gagal menjawab.');
    }
    final choice = payload['choices'] is List && (payload['choices'] as List).isNotEmpty
        ? (payload['choices'] as List).first
        : null;
    final delta = choice is Map ? choice['delta'] : null;
    final content = delta is Map ? delta['content'] : null;
    return SseDelta(text: content is String ? content : '');
  } on FormatException {
    return const SseDelta();
  }
}
