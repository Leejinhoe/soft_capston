import 'package:fairytale_hyeonlim_merged/models/app_state.dart';
import 'package:fairytale_hyeonlim_merged/models/story_model.dart';
import 'package:fairytale_hyeonlim_merged/story_page.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';

void main() {
  testWidgets('동화 본문에서는 감정 점수를 보존하고 그래프는 표시하지 않는다', (tester) async {
    final emotion = EmotionAnalysis(
      emotionLabelSource: 'kote',
      emotionLabelsAreGeneric: false,
      primaryEmotionIndex: 0,
      primaryEmotion: 'neutral',
      primaryEmotionDisplay: '중립',
      primaryScore: 0.8,
      topEmotions: [
        EmotionScoreItem(
          labelIndex: 0,
          label: 'neutral',
          labelDisplay: '중립',
          score: 0.8,
        ),
      ],
      activeEmotions: const [],
      scores: const {'neutral': 0.8},
      scoresByIndex: const {0: 0.8},
    );
    final chapter = StoryChapter(
      chapter: 1,
      text: '민호가 마을 광장에서 하린 공주님의 소식을 들었어요.',
      choiceMade: '전령에게 자세히 물어본다',
      selectedChoiceEmotion: emotion,
      storyEmotion: emotion,
    );
    final state = AppState()
      ..currentStory = StorySession(
        storyId: 'emotion-hidden-in-story',
        genre: '모험',
        age: '',
        initialPrompt: '민호의 모험',
        chapters: [chapter],
        choices: const [],
        choiceOptions: const [],
        vocab: const [],
      );

    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: const MaterialApp(home: StoryPage()),
      ),
    );
    await tester.pumpAndSettle();

    expect(chapter.selectedChoiceEmotion, same(emotion));
    expect(chapter.storyEmotion, same(emotion));
    expect(find.text('선택한 감정'), findsNothing);
    expect(find.text('이야기 감정'), findsNothing);

    await tester.pumpWidget(const SizedBox.shrink());
    state.dispose();
  });

  testWidgets('동화 단어는 강조하지 않고 터치할 수 있다', (tester) async {
    final star = VocabWord(hard: '별빛', easy: '별의 빛', definition: '별에서 나오는 빛');
    final forest = VocabWord(hard: '숲길', easy: '숲의 길', definition: '숲에 난 길');
    final story = StorySession(
      storyId: 'plain-words',
      genre: '모험',
      age: '',
      initialPrompt: '숲 이야기',
      chapters: [StoryChapter(chapter: 1, text: '별빛 숲길 따라')],
      choices: const [],
      choiceOptions: const [],
      candidateVocab: [star, forest],
      vocab: [forest],
    );
    final state = AppState()..currentStory = story;
    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: const MaterialApp(home: StoryPage()),
      ),
    );
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(
      find.text('따라'),
      300,
      scrollable: find.byType(Scrollable).first,
    );

    final regularStyle = tester.widget<Text>(find.text('따라').first).style;
    for (final word in ['별빛', '숲길']) {
      final target = find.text(word).first;
      expect(tester.widget<Text>(target).style, regularStyle);
      final gestures = tester.widgetList<GestureDetector>(
        find.ancestor(of: target, matching: find.byType(GestureDetector)),
      );
      expect(gestures.any((gesture) => gesture.onTap != null), isTrue);
    }
    await tester.pumpWidget(const SizedBox.shrink());
    state.dispose();
  });

  testWidgets('한 장면을 전체 영상처럼 만들지 않고 완성 후 합성을 안내한다', (tester) async {
    final story = StorySession(
      storyId: 'media-retry',
      dbStoryId: 'db-media-retry',
      genre: '모험',
      age: '',
      initialPrompt: '숲속 우체부',
      chapters: [
        StoryChapter(
          chapter: 1,
          text: '다온이가 숲길에서 편지를 찾았어요.',
          mediaStatus: 'failed',
          mediaError: '통합 서버에서 삽화를 만들지 못했습니다.',
        ),
      ],
      choices: const ['친구에게 편지를 전해요'],
      choiceOptions: const [],
      vocab: const [],
    );
    final state = AppState()..currentStory = story;

    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: const MaterialApp(home: StoryPage()),
      ),
    );
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(
      find.text('전체 동화 영상'),
      300,
      scrollable: find.byType(Scrollable).first,
    );

    expect(find.textContaining('현재 1장면 · 삽화 0장'), findsOneWidget);
    expect(find.textContaining('모든 장면의 삽화를 순서대로 이어 붙여요.'), findsOneWidget);
    expect(find.text('삽화 영상 만들기'), findsNothing);
    expect(find.byTooltip('삽화 다시 생성'), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox.shrink());
    state.dispose();
  });

  testWidgets('실제 영상 보기와 캐릭터 움직임 메뉴를 함께 보여준다', (tester) async {
    final story = StorySession(
      storyId: 'video-and-motion',
      dbStoryId: 'saved-video-and-motion',
      genre: '모험',
      age: '',
      initialPrompt: '숲속 우체부',
      chapters: [
        StoryChapter(
          chapter: 1,
          text: '다온이가 숲속 친구를 도와줬어요. Daon walked along the forest path.',
          imageUrl: 'https://media.example/scene.png',
          videoUrl: 'https://media.example/scene.mp4',
        ),
      ],
      choices: const [],
      choiceOptions: const [],
      vocab: const [],
      characterOverrides: const {'hero': 'male_01'},
    );
    final state = AppState()..currentStory = story;

    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: const MaterialApp(home: StoryPage()),
      ),
    );
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(
      find.text('영상 보기'),
      300,
      scrollable: find.byType(Scrollable).first,
    );

    expect(find.text('영상 보기'), findsOneWidget);
    expect(find.text('영상 다시 만들기'), findsOneWidget);
    expect(find.text('캐릭터 움직임 보기'), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox.shrink());
    state.dispose();
  });

  testWidgets('동화의 하단 메뉴가 선택한 주 메뉴로 돌아간다', (tester) async {
    final state = AppState()
      ..currentStory = StorySession(
        storyId: 'nav',
        genre: '모험',
        age: '',
        initialPrompt: '이야기',
        chapters: [StoryChapter(chapter: 1, text: '시작')],
        choices: const ['길을 떠난다'],
        choiceOptions: const [],
        vocab: const [],
      );
    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: MaterialApp(
          home: Builder(
            builder: (context) => Scaffold(
              body: TextButton(
                onPressed: () => Navigator.push(
                  context,
                  MaterialPageRoute(builder: (_) => const StoryPage()),
                ),
                child: const Text('동화 열기'),
              ),
            ),
          ),
        ),
      ),
    );
    await tester.tap(find.text('동화 열기'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('단어장'));
    await tester.pumpAndSettle();
    expect(state.selectedMainTab, 3);
    expect(find.text('동화 열기'), findsOneWidget);
    expect(state.currentStory, isNotNull);
    await tester.pumpWidget(const SizedBox.shrink());
    state.dispose();
  });

  testWidgets('원본 화면처럼 장면 아래에 선택지를 표시하고 음성 기능을 유지한다', (tester) async {
    final story = StorySession(
      storyId: 'preview',
      genre: '모험',
      age: '초등_저학년',
      initialPrompt: '별빛 숲',
      chapters: [StoryChapter(chapter: 1, text: '토끼가 별을 찾았어요.')],
      choices: const ['토끼에게 말을 걸어요', '숲길을 따라가요', '주변을 살펴봐요'],
      choiceOptions: const [],
      vocab: const [],
    );
    final state = AppState()..currentStory = story;
    await tester.pumpWidget(
      ChangeNotifierProvider.value(
        value: state,
        child: const MaterialApp(home: StoryPage()),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('동화 낭독'), findsOneWidget);
    expect(find.text('내 목소리'), findsOneWidget);
    await tester.scrollUntilVisible(
      find.text('어떻게 할까요?'),
      300,
      scrollable: find.byType(Scrollable).first,
    );
    expect(find.text('어떻게 할까요?'), findsOneWidget);
    expect(find.text('토끼에게 말을 걸어요'), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox.shrink());
    state.dispose();
  });
}
