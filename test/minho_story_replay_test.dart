import 'dart:convert';

import 'package:fairytale_hyeonlim_merged/models/app_state.dart';
import 'package:fairytale_hyeonlim_merged/services/minho_story_replay.dart';
import 'package:fairytale_hyeonlim_merged/models/story_model.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test(
    'replay matches the requested account and protagonist for any subject',
    () {
      const prompt = MinhoStoryReplay.subject;
      expect(MinhoStoryReplay.matches('2222', 'male_01', prompt), isTrue);
      expect(
        MinhoStoryReplay.matches('2222', 'male_01', '용에게 납치된 공주님을 구하러가는 이야기'),
        isTrue,
      );
      expect(
        MinhoStoryReplay.matches(
          '2222',
          'male_01',
          '용에게 납치된 공주님을 구하러 가는 어린 용사의 따뜻한 모험 동화',
        ),
        isTrue,
      );
      expect(
        MinhoStoryReplay.matches('2222', 'male_01', '용을 친구로 사귄 소년의 이야기'),
        isTrue,
      );
      expect(MinhoStoryReplay.matches('other', 'male_01', prompt), isFalse);
      expect(MinhoStoryReplay.matches('2222', 'female_01', prompt), isFalse);
      expect(
        MinhoStoryReplay.matches('2222', 'male_01', 'another story'),
        isTrue,
      );
      expect(
        MinhoStoryReplay.matches('other', 'male_01', 'another story'),
        isFalse,
      );
      expect(
        MinhoStoryReplay.matches('2222', 'female_01', 'another story'),
        isFalse,
      );
    },
  );

  test('Minho chat reflects the story ending and voice phase timing', () {
    expect(
      MinhoStoryReplay.princessAfterEndingReply,
      contains('하린 공주님은 무사히 마을로 돌아왔어'),
    );
    expect(MinhoStoryReplay.princessAfterEndingReply, contains('꽃밭에 씨앗'));
    expect(MinhoStoryReplay.voicePreparationDelay, const Duration(seconds: 3));
    expect(MinhoStoryReplay.voiceListeningDelay, const Duration(seconds: 5));
    expect(MinhoStoryReplay.voiceThinkingDelay, const Duration(seconds: 6));
  });

  test(
    'eight illustrated chapters and real scores save and reload offline',
    () async {
      FlutterSecureStorage.setMockInitialValues({});
      final waits = <Duration>[];
      final app = AppState(replayWait: (duration) async => waits.add(duration));
      addTearDown(app.dispose);
      app.currentAccountId = '2222';
      app.currentUserId = 'test-account';
      expect(
        await app.startStory(
          genre: '판타지',
          age: '초등_저학년',
          prompt: '바닷속 왕국 탐험',
          selectedHeroCharacterKey: 'male_01',
        ),
        isTrue,
      );
      final story = app.currentStory!;
      expect(story.initialPrompt, '민호와 구름산의 약속');
      expect(story.selectedHeroCharacterKey, 'male_01');
      expect(story.effectiveStoryCast.first.name, '민호');
      expect(story.chapters.single.imageUrl, contains('scene_1.jpg'));
      expect(
        await app.saveVocabularyFromStory(
          story,
          VocabWord(
            hard: '분수',
            easy: '물을 뿜는 시설',
            definition: '물을 위로 뿜어 올리도록 만든 시설이에요.',
          ),
        ),
        isTrue,
      );
      expect(
        (await MinhoStoryReplay.restore('test-account'))!.vocab.single.hard,
        '분수',
      );
      expect(story.storedPlan?['stages'], hasLength(8));
      expect(await app.continueStory(story.choices.first), isFalse);
      expect(story.currentChapter, 1);

      final media = await MinhoStoryReplay.load();
      expect(media.hasVideo, isTrue);
      await app.generateVideoForChapter(story, story.chapters.first);
      expect(story.chapters.first.videoUrl, contains('scene_1.mp4'));
      for (final (step, option) in const [2, 1, 3, 2, 3, 1, 2].indexed) {
        final choice = story.choices[option - 1];
        expect(story.choiceOptions, hasLength(3));
        expect(
          story.choiceOptions.every(
            (option) => option.emotion?.scores.length == 7,
          ),
          isTrue,
        );
        expect(await app.continueStory(choice), isTrue);
        expect(story.chapters.last.imageUrl, contains('scene_${step + 2}.jpg'));
        expect(story.chapters.last.choiceMade, choice);
        expect(story.chapters.last.selectedChoiceEmotion?.scores, hasLength(7));
      }
      expect(story.hasReachedEnding, isTrue);
      expect(story.fullStoryText.length, greaterThan(4100));
      expect(await app.finishCurrentStory(), isTrue);
      expect(app.currentStory, isNull);
      final restored = (await MinhoStoryReplay.restore('test-account'))!;
      expect(restored.chapters, hasLength(8));
      expect(restored.choiceEmotionHistory, hasLength(7));
      expect(restored.hasReachedEnding, isTrue);
      expect(MinhoStoryReplay.emotionReport(restored)['missing_choices'], 0);
      await app.analyzeStoryAndHistory(restored);
      final explanation = app.psychResultFor(restored)!;
      expect(explanation.description.split('\n\n'), hasLength(4));
      expect(explanation.description, isNot(contains('[가능한 의미]')));
      expect(explanation.description, isNot(contains('분류 점수')));
      expect(explanation.description, contains('하린이 수놓은 별 리본'));
      expect(explanation.description, contains('상대의 대답이 돌아온 뒤에야'));
      expect(explanation.description, contains('함께 심어도 될까?'));
      expect(explanation.choiceInsights, isEmpty);
      expect(explanation.caregiverPrompts, hasLength(3));
      expect(explanation.caregiverPrompts.first, contains('오늘은 함께 심고 싶지 않아'));
      final summary = MinhoStoryReplay.mergeEmotionSummary({}, restored);
      expect(summary['decisions'], 7);
      expect((summary['groups'] as List).single['averages'], hasLength(7));
      expect(await MinhoStoryReplay.restore('another-account'), isNull);
      expect(restored.chapters.first.videoUrl, contains('scene_1.mp4'));
      expect(waits, [
        ...List.filled(9, const Duration(milliseconds: 9500)),
        const Duration(seconds: 11),
      ]);
    },
  );

  test(
    'an older save receives longer prose without changing its progress',
    () async {
      const storyId = '${MinhoStoryReplay.prefix}older';
      final replay = await MinhoStoryReplay.load();
      final first = replay.response(1, storyId);
      final choice = (first['choices'] as List<String>)[1];
      final second = replay.advance(1, storyId, choice);
      FlutterSecureStorage.setMockInitialValues({
        'fairytale.minho_story.v1.older-account': jsonEncode({
          'ai_story_id': storyId,
          'title': '내가 바꾼 제목',
          'completed': false,
          'runtime_state': jsonEncode({'version': 1, 'chapter': 2}),
          'read_progress': 2,
          'pending_choices': second['choices'],
          'scenes': [
            {'step_number': 1, 'story_text': '이전 본문'},
            {'step_number': 2, 'story_text': '이전 본문', 'choice_made': choice},
          ],
        }),
      });
      final restored = (await MinhoStoryReplay.restore('older-account'))!;
      expect(restored.chapters[0].text, first['story_text']);
      expect(restored.chapters[1].text, second['story_text']);
      expect(restored.initialPrompt, '내가 바꾼 제목');
      expect(restored.readProgress, 2);
      expect(restored.allChoicesMade, [choice]);
      expect(restored.chapters[1].selectedChoiceEmotion?.scores, hasLength(7));
      expect(
        restored.chapters[1].selectedChoiceEmotion?.scores,
        (second['selected_choice_emotion'] as Map)['scores'],
      );
      expect(restored.choices, second['choices']);
      expect(restored.hasReachedEnding, isFalse);
      final partial = MinhoStoryReplay.choiceExplanation(restored);
      expect(partial.description, contains('하린이 수놓은 별 리본'));
      expect(partial.description, isNot(contains('성문')));
      expect(partial.description, isNot(contains('함께 심어도 될까?')));
      expect(partial.caregiverPrompts, hasLength(3));
    },
  );
}
