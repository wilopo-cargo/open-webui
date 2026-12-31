import 'package:flutter_test/flutter_test.dart';
import 'package:wilo_mobile/src/sse_parser.dart';

void main() {
  test('parses events split across chunks', () {
    final parser = SseParser();
    expect(parser.add('data: {"choices":[{"delta":{"content":"Ha').isEmpty, isTrue);
    final updates = parser.add('lo"}}]}\n\ndata: [DONE]\n\n');
    expect(updates.map((update) => update.text).toList(), ['Halo', '']);
    expect(updates.last.done, isTrue);
  });

  test('returns provider error from an event', () {
    final update = parseSseEvent('{"error":{"message":"Gagal"}}');
    expect(update.done, isTrue);
    expect(update.error, 'Gagal');
  });
}
