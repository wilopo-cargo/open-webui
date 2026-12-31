import 'package:flutter_test/flutter_test.dart';
import 'package:wilo_mobile/src/models.dart';

void main() {
  test('serializes add mutation', () {
    expect(ActivityMutation.add('Kirim laporan').toJson(), {'text': 'Kirim laporan'});
  });

  test('serializes toggle and remove mutations', () {
    expect(ActivityMutation.toggle('item-1', true).toJson(), {'id': 'item-1', 'done': true});
    expect(ActivityMutation.remove('item-1').toJson(), {'remove': 'item-1'});
  });
}
