import 'package:fairytale_hyeonlim_merged/widgets/voice_name_dialog.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('녹음 이름은 공백을 제거하고 빈 이름은 저장하지 않는다', (tester) async {
    String? chosen;
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: Builder(
            builder: (context) => TextButton(
              onPressed: () async =>
                  chosen = await showVoiceNameDialog(context),
              child: const Text('열기'),
            ),
          ),
        ),
      ),
    );
    await tester.tap(find.text('열기'));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), '   ');
    await tester.tap(find.text('저장'));
    await tester.pumpAndSettle();
    expect(find.text('이름을 입력해 주세요.'), findsOneWidget);
    expect(chosen, isNull);
    await tester.enterText(find.byType(TextField), '  엄마 목소리  ');
    await tester.tap(find.text('저장'));
    await tester.pumpAndSettle();
    expect(chosen, '엄마 목소리');
    expect(tester.takeException(), isNull);
  });

  testWidgets('취소하면 기존 이름을 반환하지 않는다', (tester) async {
    String? chosen = 'not opened';
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: Builder(
            builder: (context) => TextButton(
              onPressed: () async => chosen = await showVoiceNameDialog(
                context,
                initialName: '기존',
              ),
              child: const Text('열기'),
            ),
          ),
        ),
      ),
    );
    await tester.tap(find.text('열기'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('취소'));
    await tester.pumpAndSettle();
    expect(chosen, isNull);
    expect(tester.takeException(), isNull);
  });
}
