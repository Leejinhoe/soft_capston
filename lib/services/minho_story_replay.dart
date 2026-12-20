import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

import '../models/story_model.dart';

class MinhoStoryReplay {
  static const prefix = 'replay_minho_v1_';
  static const assetDirectory = 'assets/minho_story';
  static const videoPath = '$assetDirectory/scene_1.mp4';
  static const subject = '용에게 납치당한 공주님을 구하러 가는 이야기';
  static const delay = Duration(milliseconds: 9500);
  static const psychExplanationDelay = Duration(seconds: 11);
  static const voicePreparationDelay = Duration(seconds: 3);
  static const voiceListeningDelay = Duration(seconds: 5);
  static const voiceThinkingDelay = Duration(seconds: 6);
  static const princessAfterEndingReply =
      '이야기가 끝난 뒤 하린 공주님은 무사히 마을로 돌아왔어. '
      '다친 새를 돌본 다음, 지금은 구름이와 함께 광장 꽃밭에 씨앗을 심고 있지. '
      '구름이도 다음부터는 먼저 물어보기로 약속해서 모두 한결 편안해졌어.';
  static const _storage = FlutterSecureStorage();
  static const _goals = [
    '공주님이 사라졌다는 소식을 듣고 마지막으로 있었던 곳을 알아본다.',
    '정원에서 남은 단서를 찾아 구름산으로 갈 방향을 정한다.',
    '루루와 함께 갈 준비를 하고 지도에 표시된 개울을 찾는다.',
    '망가진 다리 대신 안전한 방법으로 개울을 건넌다.',
    '안개 숲을 지나며 가시에 발이 걸린 토끼를 돕는다.',
    '성에 도착해 공주의 안전과 문이 잠긴 이유를 확인한다.',
    '민호와 친구들이 역할을 나눠 성문을 열고 공주를 구한다.',
    '모두 마을로 돌아오고 구름이는 다음부터 먼저 부탁하기로 약속한다.',
  ];

  final Map<String, dynamic> _story;
  final List<dynamic> _emotions;
  final Set<String> _assets;

  MinhoStoryReplay._(this._story, this._emotions, this._assets);

  static bool matches(String? accountId, String? hero, String prompt) {
    return accountId == '2222' && hero == 'male_01';
  }

  static bool isReplay(StorySession story) => story.storyId.startsWith(prefix);

  static Future<Map<String, dynamic>> _loadStory() async =>
      jsonDecode(await rootBundle.loadString('$assetDirectory/story.json'))
          as Map<String, dynamic>;

  static Future<MinhoStoryReplay> load() async {
    final story = await _loadStory();
    final assets = (await AssetManifest.loadFromAssetBundle(
      rootBundle,
    )).listAssets().toSet();
    final emotionPath = '$assetDirectory/emotions.json';
    return MinhoStoryReplay._(
      story,
      assets.contains(emotionPath)
          ? jsonDecode(await rootBundle.loadString(emotionPath))
                as List<dynamic>
          : const [],
      assets,
    );
  }

  List<dynamic> get _scenes => _story['scenes'] as List<dynamic>;

  Map<String, Map<String, dynamic>> _scoresForScene(int chapter) {
    if (chapter < 1 || chapter > _emotions.length) return const {};
    return {
      for (final row
          in (_emotions[chapter - 1] as List).whereType<Map<String, dynamic>>())
        if (row['choice'] is String) row['choice'] as String: row,
    };
  }

  Map<String, dynamic> response(int chapter, String storyId) {
    final scene = _scenes[chapter - 1] as Map<String, dynamic>;
    final text = scene['text'] as String;
    final image = '$assetDirectory/scene_$chapter.jpg';
    final originalChoices = List<String>.from(scene['choices'] as List);
    final shift = const [2, 0, 1, 2, 1, 0, 2, 0][chapter - 1];
    final choices = [
      ...originalChoices.skip(shift),
      ...originalChoices.take(shift),
    ];
    final byChoice = _scoresForScene(chapter);
    return {
      'story_id': storyId,
      'title': _story['title'],
      'chapter': chapter,
      'story_text': text,
      'new_text': text,
      'choices': choices,
      'choice_emotions': [for (final choice in choices) byChoice[choice]],
      'choice_metadata': [
        for (final choice in choices) {'text': choice},
      ],
      'choice_assessment': const <String, dynamic>{},
      'emotion_scoring_enabled': false,
      'emotion_classifier_available': _emotions.isNotEmpty,
      'story_emotion': null,
      'image_b64': null,
      'characters': _story['characters'],
      'character_overrides': {'hero': 'male_01'},
      'story_cast': [
        for (final entry in (_story['characters'] as Map).entries)
          {
            'role': entry.key,
            'name': entry.value,
            if (entry.key == 'hero') 'character_key': 'male_01',
          },
      ],
      'runtime_state': jsonEncode({
        'version': 1,
        'chapter': chapter,
        'content_revision': _story['revision'] ?? 1,
      }),
      if (chapter == 1)
        'story_plan': {
          'title': _story['title'],
          'goal': '구름산 성에 갇힌 하린 공주를 구한다.',
          'characters': _story['characters'],
          'stages': [
            for (final (i, goal) in _goals.indexed)
              {'stage': i + 1, 'goal': goal},
          ],
        },
      'scene_contract': {
        'version': 1,
        'character_key': 'male_01',
        'scene_goal': _goals[chapter - 1],
      },
      if (_assets.contains(image)) 'image_url': 'asset:///$image',
      'vocab': const [],
      'completed': chapter == _scenes.length,
    };
  }

  Map<String, dynamic> advance(int chapter, String storyId, String choice) {
    if (chapter < 1 || chapter >= _scenes.length) {
      throw StateError('이미 이야기가 끝났어요.');
    }
    final expected = (_scenes[chapter - 1] as Map)['choice'];
    if (choice != expected) {
      throw StateError('이 선택으로는 이어지는 장면이 없어요. 다른 선택지를 골라 주세요.');
    }
    final previous = response(chapter, storyId);
    final choices = previous['choices'] as List;
    return {
      ...response(chapter + 1, storyId),
      'selected_choice_emotion':
          (previous['choice_emotions'] as List)[choices.indexOf(choice)],
      'decision_record': {
        'step': chapter,
        'choice': choice,
        'offered_choices': choices,
      },
    };
  }

  bool get hasVideo => _assets.contains(videoPath);

  static Map<String, dynamic> snapshot(StorySession story) => {
    'ai_story_id': story.storyId,
    'title': story.initialPrompt,
    'genre': story.genre,
    'target_age': story.age,
    'created_at': story.createdAt?.toIso8601String(),
    'characters': story.characters,
    'character_overrides': story.characterOverrides,
    'story_cast': [
      for (final member in story.storyCast)
        {
          'role': member.role,
          'name': member.name,
          'character_key': member.characterKey,
          'profile_name': member.profileName,
          'source_description': member.sourceDescription,
        },
    ],
    'runtime_state': story.runtimeState,
    'story_plan': story.storedPlan,
    'pending_choices': story.choices,
    'pending_choice_emotions': [
      for (final option in story.choiceOptions) option.emotion?.toJson(),
    ],
    'completed': story.hasReachedEnding,
    'read_progress': story.readProgress,
    'vocab': [
      for (final word in story.vocab)
        {'hard': word.hard, 'easy': word.easy, 'definition': word.definition},
    ],
    'scenes': [
      for (final chapter in story.chapters)
        {
          'step_number': chapter.chapter,
          'story_text': chapter.text,
          'choice_made': chapter.choiceMade,
          'offered_choices': chapter.offeredChoices,
          'scene_contract': chapter.sceneContract,
          'image_url': chapter.imageUrl,
          'video_url': chapter.videoUrl,
          'selected_choice_emotion': chapter.selectedChoiceEmotion?.toJson(),
          'story_emotion': chapter.storyEmotion?.toJson(),
        },
    ],
  };

  static String _key(String owner) => 'fairytale.minho_story.v1.$owner';

  static Future<StorySession?> restore(String owner) async {
    final json = await _storage.read(key: _key(owner));
    if (json == null) return null;
    final saved = jsonDecode(json) as Map<String, dynamic>;
    if (saved['ai_story_id']?.toString().startsWith(prefix) == true) {
      final story = await _loadStory();
      final rawState = saved['runtime_state'];
      final state = rawState is String
          ? jsonDecode(rawState) as Map<String, dynamic>
          : <String, dynamic>{};
      final revision = (story['revision'] as int?) ?? 1;
      if (revision > ((state['content_revision'] as int?) ?? 1)) {
        // Refresh only the prose; preserve all previously recorded choices.
        final chapters = story['scenes'] as List;
        for (final savedScene in (saved['scenes'] as List).whereType<Map>()) {
          final step = (savedScene['step_number'] as num?)?.toInt();
          if (step == null || step < 1 || step > chapters.length) continue;
          savedScene['story_text'] = (chapters[step - 1] as Map)['text'];
        }
        saved['runtime_state'] = jsonEncode({
          ...state,
          'content_revision': revision,
        });
      }
    }
    final restored = StorySession.fromDatabaseJson(saved);
    await restoreMissingChoiceScores(restored);
    return restored;
  }

  static Future<void> restoreMissingChoiceScores(StorySession story) async {
    if (!isReplay(story)) return;
    final missing = story.chapters.where(
      (chapter) =>
          chapter.choiceMade?.trim().isNotEmpty == true &&
          chapter.selectedChoiceEmotion?.scores.isNotEmpty != true,
    );
    if (missing.isEmpty) return;
    final replay = await load();
    for (final chapter in missing) {
      // A recorded choice belongs to the scene before its consequence.
      final row = replay._scoresForScene(
        chapter.chapter - 1,
      )[chapter.choiceMade!.trim()];
      if (row != null)
        chapter.selectedChoiceEmotion = EmotionAnalysis.fromJson(row);
    }
  }

  static Future<void> save(String owner, StorySession story) =>
      _storage.write(key: _key(owner), value: jsonEncode(snapshot(story)));

  static Future<void> delete(String owner) => _storage.delete(key: _key(owner));

  static Map<String, dynamic> emotionReport(StorySession story) {
    final history = story.choiceEmotionHistory;
    final scored = history.where(
      (item) => item.emotion?.scores.isNotEmpty == true,
    );
    final items = [
      for (final item in scored)
        {
          'step': item.step,
          'label': item.emotion!.displayLabel,
          'status':
              item.emotion!.classificationStatus ??
              (item.emotion!.displayLabel.isEmpty ? 'uncertain' : 'classified'),
          'scores': item.emotion!.scores,
        },
    ];
    return {
      'model': scored.isEmpty ? '' : scored.first.emotion!.emotionLabelSource,
      'items': items,
      'missing_choices': history.length - items.length,
    };
  }

  static const _askMessenger = '전령에게 공주가 사라진 곳을 자세히 묻는다';
  static const _askLulu = '루루에게 구름산으로 가는 길을 부탁한다';
  static const _followStream = '개울을 따라 다리까지 천천히 간다';
  static const _callInFog = '안개 속에서 서로의 이름을 부르며 걷는다';
  static const _followRabbit = '토끼가 알려 준 오솔길로 간다';
  static const _checkHarin = '공주에게 다친 곳이 없는지 묻는다';
  static const _hearBoth = '구름이와 공주가 서로의 마음을 이야기하도록 돕는다';

  static const _conversationQuestions = {
    _askMessenger:
        '나무 검을 내려놓고 전령에게 다가간 민호의 모습을 떠올려 보세요. 민호는 무엇을 알고 있었고, 무엇부터 알아봐야 했을까요? 전령에게 한 가지 더 묻는다면요?',
    _askLulu:
        '루루는 높은 봉우리 뒤는 모른다고 말했어요. 민호가 그 말을 듣고 오히려 마음이 놓인 건 왜였을까요? 여러분이라면 루루에게 뭐라고 답하고 싶나요?',
    _followStream:
        '지름길처럼 보이는 언덕과 물소리가 나는 개울길을 떠올려 보세요. 각각 가까이 가 보면 무엇을 알아낼 수 있을까요? 두 길 사이에서 마음을 바꿀 만한 단서는 무엇인가요?',
    _callInFog:
        '안개가 짙어 루루를 불렀는데 대답이 돌아오지 않는다고 상상해 보세요. 민호와 루루가 서로를 놓치지 않도록 어떤 말을 미리 약속하면 좋을까요?',
    _followRabbit:
        '불빛이 보이는 큰길과 토끼가 알려 준 오솔길 중 하나를 골라야 했어요. 민호와 루루가 서로 다른 길을 골랐다면, 두 친구는 무엇을 확인하고 함께 결정할 수 있을까요?',
    _checkHarin:
        '한 사람은 성문 안에 있는 하린, 한 사람은 밖에 있는 민호가 되어 보세요. 서로 보이는 것이 다른 두 사람은 문을 열기 위해 무슨 말을 주고받아야 할까요?',
    _hearBoth:
        '첫 만남과 마지막 꽃밭 장면에서 하린이 대답할 수 있었던 순간을 비교해 보세요. 꽃밭에서 하린이 “오늘은 함께 심고 싶지 않아”라고 했다면, 구름이는 뭐라고 답할 수 있었을까요?',
  };

  static PsychResult choiceExplanation(StorySession story) {
    final records = story.choiceEmotionHistory;
    final picked = records.map((record) => record.choice).toSet();
    final reachedEnding = picked.contains(_hearBoth);
    final start = [
      if (picked.contains(_askMessenger))
        '하린을 구하러 당장 뛰어가고 싶었던 민호는 나무 검을 내려놓고 전령에게 먼저 물었어요. '
            '그 몇 마디 덕분에 막연히 용을 쫓는 대신 동쪽 정원으로 갈 수 있었고, 거기서 하린이 수놓은 별 리본을 발견했지요. '
            '여기서 잠깐 멈춘 건 마음이 덜 급해서가 아니라, 급한 마음으로 놓치기 쉬운 사실을 확인하려는 행동이었어요.',
      if (picked.contains(_askLulu))
        '루루에게도 길을 물었지만, 루루는 산 너머까지 다 안다고 하지 않았어요. 아는 곳과 모르는 곳을 나눠 말하자 두 친구는 막연한 추측 대신 함께 갈 수 있는 곳부터 정할 수 있었어요.',
    ];
    final journey = [
      if (picked.contains(_followStream))
        '개울을 따라 도착한 다리에서는 루루가 굴린 솔방울 하나가 판단을 바꿨어요. 건너편이 보인다는 것과, 지금 눈앞의 널빤지를 밟아도 된다는 건 다른 이야기였으니까요.',
      if (picked.contains(_callInFog))
        '안개 속에서는 방패에 비친 빛을 쫓기보다 서로를 불렀어요. 상대의 대답이 돌아온 뒤에야 한 걸음을 떼는 장면에서는, 앞서가는 것보다 함께 도착하는 일이 더 중요했어요.',
      if (picked.contains(_followRabbit))
        '그러다 가시덤불에 걸린 토끼를 도왔고, 민호는 멀리 보이는 불빛 대신 토끼가 알려 준 오솔길을 택했어요. 도움을 주는 쪽과 받는 쪽이 꼭 정해져 있지 않다는 걸 보여주는 장면이에요.',
    ];
    final paragraphs = [
      if (start.isNotEmpty) start.join(' '),
      if (journey.isNotEmpty) journey.join(' '),
      if (picked.contains(_checkHarin))
        '성문 앞에서도 민호는 자물쇠를 살피기 전에 하린이 다치지 않았는지 물었어요. '
            '하린은 괜찮다고 답하고, 문 안쪽에서 걸쇠를 들어 올리는 방법도 알려 줬지요. '
            '이야기에서 그 질문은 하린의 안부를 확인하는 데 그치지 않아요. 하린이 자기 상황을 설명하고 해결에 직접 참여할 틈을 만들어 줘요.',
      if (reachedEnding)
        '문이 열린 뒤 곧장 마을로 돌아갈 수도 있었어요. 대신 민호는 구름이에게 하린이 어떤 일을 겪었는지 들어 달라고 했어요. '
            '구름이가 새를 살리고 싶었다는 사정을 이해한다고 해서, 아무 설명도 듣지 못한 채 낯선 곳으로 끌려간 하린의 두려움이 사라지는 건 아니에요. '
            '구름이는 하린의 말을 다 듣고 자기 행동을 사과했어요. 며칠 뒤 꽃밭에서 “함께 심어도 될까?”라고 물으며 하린의 대답을 기다렸고요. '
            '그래서 이 동화에서 화해는 사과 한마디로 끝나지 않아요. 다시 부탁할 일이 생겼을 때, 예전과 다르게 상대의 뜻을 확인하는 데까지 이어져요.',
    ];

    final prompts = <String>{
      if (reachedEnding) ...[
        _conversationQuestions[_hearBoth]!,
        '구름이가 놓치고 싶지 않았던 것과 하린이 알고 싶었던 것은 어떻게 달랐을까요? 한 명씩 두 인물의 입장이 되어, 그날 상대에게 하고 싶었던 말을 한 문장씩 해 보세요.',
        if (picked.contains(_callInFog)) _conversationQuestions[_callInFog]!,
      ],
      for (final record in records.reversed)
        if (_conversationQuestions[record.choice] case final question?)
          question,
      '이 장면에서 다른 선택을 했다면 무엇이 가장 먼저 달라졌을까요?',
      '민호와 같은 곳에 있었다면 누구에게 어떤 말을 건네고 싶나요?',
      '이 장면을 다른 인물의 눈으로 보면 무엇이 다르게 보일까요?',
    }.take(3).toList(growable: false);

    return PsychResult(
      type: reachedEnding ? '대답을 기다릴 줄 알게 된 모험' : '민호가 길을 찾는 방법',
      description: paragraphs.isEmpty
          ? '“${records.last.choice}”를 골랐어요. 이 기록만으로는 왜 그 방법을 골랐는지 알 수 없지만, 그때 민호가 알고 있던 것과 아직 몰랐던 것을 나눠 생각해 볼 수 있어요.'
          : paragraphs.join('\n\n'),
      traits: const {},
      caregiverPrompts: prompts,
    );
  }

  static Map<String, dynamic> mergeEmotionSummary(
    Map<String, dynamic> summary,
    StorySession story,
  ) {
    final report = emotionReport(story);
    final items = report['items'] as List<Map<String, dynamic>>;
    if (items.isEmpty) return summary;
    final model = report['model'] as String;
    final labels = (items.first['scores'] as Map<String, double>).keys.toList()
      ..sort();
    final averages = {
      for (final label in labels)
        label:
            items.fold<double>(
              0,
              (sum, item) =>
                  sum + (item['scores'] as Map<String, double>)[label]!,
            ) /
            items.length,
    };
    final groups = [
      for (final entry
          in (summary['groups'] as List? ?? const []).whereType<Map>())
        Map<String, dynamic>.from(entry),
    ];
    final index = groups.indexWhere((group) {
      final remoteLabels = group['labels'] as List? ?? const [];
      return group['model'] == model &&
          remoteLabels.length == labels.length &&
          labels.every(remoteLabels.contains);
    });
    final previous = index < 0 ? <String, dynamic>{} : groups[index];
    final previousCount = (previous['decisions'] as num?)?.toInt() ?? 0;
    final previousAverages = previous['averages'] as Map? ?? const {};
    final count = previousCount + items.length;
    final group = <String, dynamic>{
      'model': model,
      'labels': labels,
      'decisions': count,
      'averages': {
        for (final label in labels)
          label:
              (((previousAverages[label] as num?) ?? 0) * previousCount +
                  averages[label]! * items.length) /
              count,
      },
      'trend': [
        ...(previous['trend'] as List? ?? []).reversed
            .take(4)
            .toList()
            .reversed,
        {
          'story_id': story.storyId,
          'title': story.initialPrompt,
          'averages': averages,
          'recorded_at': story.createdAt?.toIso8601String(),
        },
      ],
    };
    if (index < 0) {
      groups.add(group);
    } else {
      groups[index] = group;
    }
    return {
      ...summary,
      'groups': groups,
      'models': {...(summary['models'] as List? ?? const []), model}.toList(),
      'analyzed_stories': ((summary['analyzed_stories'] as num?) ?? 0) + 1,
      'total_stories': ((summary['total_stories'] as num?) ?? 0) + 1,
      'decisions': ((summary['decisions'] as num?) ?? 0) + items.length,
    };
  }
}
