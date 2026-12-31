import 'package:flutter_test/flutter_test.dart';
import 'package:wilo_mobile/src/models.dart';

void main() {
  test('orders a chat history by the current message chain', () {
    final messages = <String, dynamic>{
      'user': {'id': 'user', 'role': 'user', 'content': 'Halo', 'parentId': null},
      'assistant': {'id': 'assistant', 'role': 'assistant', 'content': 'Hai', 'parentId': 'user'},
    };

    final ordered = orderedMessageMaps(messages, 'assistant');

    expect(ordered.map((message) => message['id']).toList(), ['user', 'assistant']);
  });
}
