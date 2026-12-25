// Smoke test: verify session state helpers compile and behave.
import 'package:flutter_test/flutter_test.dart';

import 'package:screenconnect/main.dart';

void main() {
  test('session defaults', () {
    expect(session.mode, 'share');
    expect(session.connected, isFalse);
  });

  test('session supports notification', () {
    var notified = 0;
    session.addListener(() => notified++);
    session.mode = 'mirror';
    session.notifyListeners();
    expect(notified, greaterThanOrEqualTo(1));
  });
}