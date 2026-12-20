import 'dart:typed_data';

import 'character_profile.dart';

class VocabWord {
  final String? id;
  final String? userId;
  final String? originStoryId;
  final String? sourceStoryTitle;
  final String hard;
  final String easy;
  final String definition;
  final DateTime? createdAt;

  VocabWord({
    this.id,
    this.userId,
    this.originStoryId,
    this.sourceStoryTitle,
    required this.hard,
    required this.easy,
    required this.definition,
    this.createdAt,
  });

  factory VocabWord.fromJson(Map<String, dynamic> json) {
    final meaning = json['definition'] ?? json['meaning'] ?? '';
    return VocabWord(
      id: json['id']?.toString(),
      userId: json['user_id']?.toString(),
      originStoryId: json['origin_story_id']?.toString(),
      sourceStoryTitle:
          json['source_story_title']?.toString() ??
          json['origin_story_title']?.toString(),
      hard: json['hard']?.toString() ?? json['word']?.toString() ?? '',
      easy: json['easy']?.toString() ?? meaning.toString(),
      definition: meaning.toString(),
      createdAt:
          DateTime.tryParse(json['created_at']?.toString() ?? '') ??
          DateTime.tryParse(json['saved_at']?.toString() ?? ''),
    );
  }

  VocabWord copyWith({
    String? id,
    String? userId,
    String? originStoryId,
    String? sourceStoryTitle,
    String? hard,
    String? easy,
    String? definition,
    DateTime? createdAt,
  }) {
    return VocabWord(
      id: id ?? this.id,
      userId: userId ?? this.userId,
      originStoryId: originStoryId ?? this.originStoryId,
      sourceStoryTitle: sourceStoryTitle ?? this.sourceStoryTitle,
      hard: hard ?? this.hard,
      easy: easy ?? this.easy,
      definition: definition ?? this.definition,
      createdAt: createdAt ?? this.createdAt,
    );
  }
}

class EmotionScoreItem {
  final int labelIndex;
  final String label;
  final String labelDisplay;
  final double score;

  EmotionScoreItem({
    required this.labelIndex,
    required this.label,
    required this.labelDisplay,
    required this.score,
  });

  factory EmotionScoreItem.fromJson(Map<String, dynamic> json) {
    return EmotionScoreItem(
      labelIndex: (json['label_index'] as num?)?.toInt() ?? -1,
      label: json['label']?.toString() ?? '',
      labelDisplay: json['label_display']?.toString() ?? '',
      score: (json['score'] as num?)?.toDouble() ?? 0,
    );
  }

  Map<String, dynamic> toJson() => {
    'label_index': labelIndex,
    'label': label,
    'label_display': labelDisplay,
    'score': score,
  };
}

class EmotionAnalysis {
  final String emotionLabelSource;
  final bool emotionLabelsAreGeneric;
  final int? primaryEmotionIndex;
  final String primaryEmotion;
  final String primaryEmotionDisplay;
  final double primaryScore;
  final List<EmotionScoreItem> topEmotions;
  final List<EmotionScoreItem> activeEmotions;
  final Map<String, double> scores;
  final Map<int, double> scoresByIndex;
  final String? classificationStatus;

  EmotionAnalysis({
    required this.emotionLabelSource,
    required this.emotionLabelsAreGeneric,
    required this.primaryEmotionIndex,
    required this.primaryEmotion,
    required this.primaryEmotionDisplay,
    required this.primaryScore,
    required this.topEmotions,
    required this.activeEmotions,
    required this.scores,
    required this.scoresByIndex,
    this.classificationStatus,
  });

  factory EmotionAnalysis.fromJson(Map<String, dynamic> json) {
    final source = json['emotion_label_source']?.toString() ?? '';
    if (json['emotion_scoring_enabled'] == false ||
        source.startsWith('qwen_contextual') ||
        json['score_kind'] == 'uncalibrated_model_estimate') {
      // Older saved LLM scores remain on disk but are not used by the app.
      return EmotionAnalysis(
        emotionLabelSource: source,
        emotionLabelsAreGeneric: false,
        primaryEmotionIndex: null,
        primaryEmotion: '',
        primaryEmotionDisplay: '',
        primaryScore: 0,
        topEmotions: const [],
        activeEmotions: const [],
        scores: const {},
        scoresByIndex: const {},
      );
    }
    final rawScores = (json['scores'] as Map<String, dynamic>? ?? {});
    final rawScoresByIndex =
        (json['scores_by_index'] as Map<String, dynamic>? ?? {});

    return EmotionAnalysis(
      emotionLabelSource: json['emotion_label_source']?.toString() ?? '',
      emotionLabelsAreGeneric:
          json['emotion_labels_are_generic'] as bool? ?? false,
      primaryEmotionIndex: (json['primary_emotion_index'] as num?)?.toInt(),
      primaryEmotion: json['primary_emotion']?.toString() ?? '',
      primaryEmotionDisplay: json['primary_emotion_display']?.toString() ?? '',
      primaryScore: (json['primary_score'] as num?)?.toDouble() ?? 0,
      topEmotions: (json['top_emotions'] as List? ?? [])
          .map((e) => EmotionScoreItem.fromJson(e as Map<String, dynamic>))
          .toList(),
      activeEmotions: (json['active_emotions'] as List? ?? [])
          .map((e) => EmotionScoreItem.fromJson(e as Map<String, dynamic>))
          .toList(),
      scores: rawScores.map((k, v) => MapEntry(k, (v as num).toDouble())),
      scoresByIndex: rawScoresByIndex.map(
        (k, v) => MapEntry(int.tryParse(k) ?? -1, (v as num).toDouble()),
      ),
      classificationStatus: json['classification_status']?.toString(),
    );
  }

  String get displayLabel {
    if (primaryEmotionDisplay.trim().isNotEmpty) {
      return primaryEmotionDisplay.trim();
    }
    return primaryEmotion.trim();
  }

  Map<String, dynamic> toJson() => {
    'emotion_label_source': emotionLabelSource,
    'emotion_labels_are_generic': emotionLabelsAreGeneric,
    'primary_emotion_index': primaryEmotionIndex,
    'primary_emotion': primaryEmotion,
    'primary_emotion_display': primaryEmotionDisplay,
    'primary_score': primaryScore,
    'top_emotions': topEmotions.map((item) => item.toJson()).toList(),
    'active_emotions': activeEmotions.map((item) => item.toJson()).toList(),
    'scores': scores,
    if (classificationStatus != null) 'classification_status': classificationStatus,
    'scores_by_index': scoresByIndex.map(
      (key, value) => MapEntry(key.toString(), value),
    ),
  };
}

class StoryChoiceEmotion {
  final int step;
  final String choice;
  final EmotionAnalysis? emotion;

  const StoryChoiceEmotion({
    required this.step,
    required this.choice,
    this.emotion,
  });

  Map<String, dynamic> toJson() {
    final analysis = emotion;
    return {
      'step': step,
      'choice': choice,
      'primary_emotion': analysis?.displayLabel ?? '',
      'primary_score': analysis?.primaryScore ?? 0.0,
      'top_emotions':
          analysis?.topEmotions.map((item) => item.toJson()).toList() ??
          const [],
      'scores': analysis?.scores ?? const <String, double>{},
    };
  }
}

class StoryCharacter {
  final String name;
  final String role;
  final String personality;
  final String greeting;
  final String avatarEmoji;
  final String gender;

  const StoryCharacter({
    required this.name,
    required this.role,
    required this.personality,
    required this.greeting,
    required this.avatarEmoji,
    this.gender = 'unknown',
  });

  factory StoryCharacter.fromJson(Map<String, dynamic> json) {
    return StoryCharacter(
      name: json['name']?.toString().trim() ?? '',
      role: json['role']?.toString().trim() ?? '이야기 속 친구',
      personality: json['personality']?.toString().trim() ?? '따뜻하고 다정해요',
      greeting: json['greeting']?.toString().trim() ?? '',
      avatarEmoji: json['avatar_emoji']?.toString().trim() ?? '✨',
      gender: _normalizeCharacterGender(json['gender']),
    );
  }

  Map<String, dynamic> toJson() => {
    'name': name,
    'role': role,
    'personality': personality,
    'greeting': greeting,
    'avatar_emoji': avatarEmoji,
    'gender': gender,
  };
}

String _normalizeCharacterGender(dynamic value) {
  switch (value?.toString().trim().toLowerCase()) {
    case 'male':
    case 'm':
    case '남':
    case '남성':
    case '남자':
    case '소년':
      return 'male';
    case 'female':
    case 'f':
    case '여':
    case '여성':
    case '여자':
    case '소녀':
      return 'female';
    default:
      return 'unknown';
  }
}

class CharacterChatMessage {
  final String role;
  final String content;
  final DateTime createdAt;

  CharacterChatMessage({
    required this.role,
    required this.content,
    DateTime? createdAt,
  }) : createdAt = createdAt ?? DateTime.now();

  bool get isUser => role == 'user';

  Map<String, dynamic> toJson() => {'role': role, 'content': content};
}

class CharacterChatReply {
  final String reply;
  final List<String> suggestedReplies;

  const CharacterChatReply({
    required this.reply,
    this.suggestedReplies = const [],
  });

  factory CharacterChatReply.fromJson(Map<String, dynamic> json) {
    return CharacterChatReply(
      reply: json['reply']?.toString().trim() ?? '',
      suggestedReplies: (json['suggested_replies'] as List? ?? const [])
          .map((item) => item.toString().trim())
          .where((item) => item.isNotEmpty)
          .take(3)
          .toList(),
    );
  }
}

class ChoiceOption {
  final String text;
  final EmotionAnalysis? emotion;

  ChoiceOption({required this.text, this.emotion});
}

class SceneMediaResult {
  final String? imageUrl;
  final String? videoUrl;
  final String? provider;
  final double? elapsedSeconds;
  final bool saved;
  final String? jobId;
  final String? status;
  final String? statusUrl;
  final String? error;
  final bool includeVideoRequested;
  final String? videoStatus;

  const SceneMediaResult({
    this.imageUrl,
    this.videoUrl,
    this.provider,
    this.elapsedSeconds,
    this.saved = false,
    this.jobId,
    this.status,
    this.statusUrl,
    this.error,
    this.includeVideoRequested = false,
    this.videoStatus,
  });

  bool get hasMedia =>
      (imageUrl?.trim().isNotEmpty ?? false) ||
      (videoUrl?.trim().isNotEmpty ?? false);
  bool get isPartial => status?.toLowerCase() == 'partial';

  factory SceneMediaResult.fromJson(Map<String, dynamic> json) {
    final rawResult = json['result'];
    final result = rawResult is Map
        ? Map<String, dynamic>.from(rawResult)
        : <String, dynamic>{};
    final rawRequest = json['request'];
    final request = rawRequest is Map
        ? Map<String, dynamic>.from(rawRequest)
        : <String, dynamic>{};
    final rawMetadata = result['metadata'] ?? json['result_metadata'];
    final metadata = rawMetadata is Map
        ? Map<String, dynamic>.from(rawMetadata)
        : <String, dynamic>{};
    String? readString(String key) {
      final nestedValue = result[key];
      if (nestedValue != null) return nestedValue.toString();

      final topLevelValue = json[key];
      if (topLevelValue != null) return topLevelValue.toString();

      return null;
    }

    bool readBool(String key, {bool fallback = false}) {
      final nestedValue = result[key];
      if (nestedValue is bool) return nestedValue;

      final topLevelValue = json[key];
      if (topLevelValue is bool) return topLevelValue;

      return fallback;
    }

    double? readDouble(String key) {
      final nestedValue = result[key];
      if (nestedValue is num) return nestedValue.toDouble();

      final topLevelValue = json[key];
      if (topLevelValue is num) return topLevelValue.toDouble();

      return null;
    }

    return SceneMediaResult(
      imageUrl: readString('image_url'),
      videoUrl: readString('video_url'),
      provider: readString('provider'),
      elapsedSeconds: readDouble('elapsed_seconds'),
      saved: readBool('saved'),
      jobId: readString('job_id'),
      status: readString('status'),
      statusUrl: readString('status_url'),
      error: readString('error') ?? metadata['video_error']?.toString(),
      includeVideoRequested: request['include_video'] as bool? ?? false,
      videoStatus: metadata['video_status']?.toString(),
    );
  }
}

class StoryChapter {
  final int chapter;
  final String text;
  final String? choiceMade;
  final List<String> offeredChoices;
  String? imageUrl;
  String? videoUrl;
  String? mediaJobId;
  String? mediaStatus;
  String? mediaError;
  Map<String, dynamic>? sceneContract;
  final DateTime? createdAt;
  Uint8List? imageBytes;
  EmotionAnalysis? storyEmotion;
  EmotionAnalysis? selectedChoiceEmotion;

  StoryChapter({
    required this.chapter,
    required this.text,
    this.choiceMade,
    this.offeredChoices = const [],
    this.imageUrl,
    this.videoUrl,
    this.mediaJobId,
    this.mediaStatus,
    this.mediaError,
    this.sceneContract,
    this.createdAt,
    this.imageBytes,
    this.storyEmotion,
    this.selectedChoiceEmotion,
  });
}

bool _isStoryRoleKey(String value) {
  const roleKeys = {
    'hero',
    'protagonist',
    'heroine',
    'main_character',
    'main character',
    '주인공',
    '주역',
    'target',
    'princess',
    'prince',
    '구출 대상',
    'companion',
    'guide',
    'mentor',
    'helper',
    'warrior',
    'explorer',
    'guardian',
    'mage',
    'fairy',
    'antagonist',
    'villain',
    'rival',
    '동료',
    '안내자',
    '조력자',
    '적대자',
    '라이벌',
    '공주',
    '왕자',
    '요정',
    '전사',
    '탐험가',
    '수호자',
    '마법사',
  };
  return roleKeys.contains(value.trim().toLowerCase());
}

bool _isHeroRole(String value) {
  const heroRoles = {
    'hero',
    'protagonist',
    'heroine',
    'main_character',
    'main character',
    '주인공',
    '주역',
  };
  return heroRoles.contains(value.trim().toLowerCase());
}

String _letterRoleFallback(String role, int ordinal) {
  switch (role.trim().toLowerCase()) {
    case 'hero':
    case 'protagonist':
    case 'heroine':
    case 'main_character':
    case 'main character':
    case '주인공':
    case '주역':
      return '주인공';
    case 'target':
    case 'princess':
    case 'prince':
    case '구출 대상':
    case '공주':
    case '왕자':
      return '소중한 친구';
    case 'companion':
    case '동료':
      return '동료';
    case 'guide':
    case 'mentor':
    case '안내자':
      return '안내자';
    case 'antagonist':
    case 'villain':
    case 'rival':
    case '적대자':
    case '라이벌':
      return '맞서는 인물';
    default:
      return '동화 친구 $ordinal';
  }
}

class StoryCastMember {
  final String role;
  final String name;
  final String characterKey;
  final String? profileName;
  final String? sourceDescription;

  const StoryCastMember({
    required this.role,
    required this.name,
    required this.characterKey,
    this.profileName,
    this.sourceDescription,
  });

  factory StoryCastMember.fromJson(Map<String, dynamic> json) {
    return StoryCastMember(
      role: json['role']?.toString().trim() ?? '',
      name: json['name']?.toString().trim() ?? '',
      characterKey: json['character_key']?.toString().trim() ?? '',
      profileName: _nullableText(json['profile_name']),
      sourceDescription: _nullableText(json['source_description']),
    );
  }

  factory StoryCastMember.fromCharacter(
    String role,
    String description, {
    String? nameHint,
  }) {
    final quotedName = RegExp(
      "['\"]([^'\"]+)['\"]",
    ).firstMatch(description)?.group(1);
    final hintedName = nameHint?.trim() ?? '';
    return StoryCastMember(
      role: role,
      name: hintedName.isNotEmpty
          ? hintedName
          : quotedName?.trim().isNotEmpty == true
          ? quotedName!.trim()
          : _isStoryRoleKey(role)
          ? _letterRoleFallback(role, 1)
          : role.trim(),
      characterKey: '',
      sourceDescription: description.trim(),
    );
  }

  String letterDisplayName({int ordinal = 1}) {
    final candidate = name.trim();
    final normalized = candidate.toLowerCase();
    final placeholder =
        candidate.isEmpty ||
        normalized == 'the selected story protagonist' ||
        normalized == 'selected story protagonist' ||
        normalized == '프로필 배정 대기';
    final sentenceLike =
        candidate.length > 20 || RegExp(r'[.!?。！？\n]').hasMatch(candidate);
    if (!placeholder && !sentenceLike && candidate != '주인공') {
      return candidate;
    }

    final quotedName = RegExp(
      "['\"“‘]([^'\"”’]{1,16})['\"”’]",
    ).firstMatch(candidate)?.group(1)?.trim();
    if (quotedName != null && quotedName.isNotEmpty) return quotedName;

    final selectedProfileName = profileName?.trim() ?? '';
    if (_isHeroRole(role) && selectedProfileName.isNotEmpty) {
      return selectedProfileName;
    }
    return _letterRoleFallback(role, ordinal);
  }

  String get identityLabel {
    final profile = profileName?.trim() ?? '';
    if (profile.isNotEmpty) return profile;
    if (characterKey.isNotEmpty) return characterKey;
    return '프로필 배정 대기';
  }

  static String? _nullableText(dynamic value) {
    final text = value?.toString().trim() ?? '';
    return text.isEmpty ? null : text;
  }
}

class StorySession {
  String storyId;
  String? dbStoryId;
  String? assembledVideoUrl;
  String? assembledVideoStatus;
  String? assembledVideoError;
  bool persistedCompleted;
  bool isCommunityShared;

  /// AI 서버가 재시작된 뒤에도 이어 쓰기에 사용하는 직렬화된 게임 상태입니다.
  String? runtimeState;
  Map<String, dynamic>? storedPlan;
  String genre;
  String age;
  String initialPrompt;
  List<StoryChapter> chapters;
  List<String> choices;
  List<ChoiceOption> choiceOptions;
  List<VocabWord> candidateVocab;
  List<VocabWord> vocab;
  Map<String, String> characters;
  Map<String, String> characterOverrides;
  List<StoryCastMember> storyCast;
  List<String> allChoicesMade;
  int currentChapter;
  int readProgress;
  final DateTime? createdAt;
  final Set<String> syncedVocabKeys;
  final Set<int> syncedChapterNumbers;
  final Set<int> mediaGenerationChapterNumbers;

  StorySession({
    required this.storyId,
    this.dbStoryId,
    this.assembledVideoUrl,
    this.assembledVideoStatus,
    this.assembledVideoError,
    this.persistedCompleted = false,
    this.isCommunityShared = false,
    this.runtimeState,
    this.storedPlan,
    required this.genre,
    required this.age,
    required this.initialPrompt,
    required this.chapters,
    required this.choices,
    required this.choiceOptions,
    this.candidateVocab = const [],
    required this.vocab,
    this.characters = const {},
    this.characterOverrides = const {},
    this.storyCast = const [],
    this.allChoicesMade = const [],
    this.currentChapter = 1,
    this.readProgress = 1,
    this.createdAt,
    Set<String>? syncedVocabKeys,
    Set<int>? syncedChapterNumbers,
    Set<int>? mediaGenerationChapterNumbers,
  }) : syncedVocabKeys = syncedVocabKeys ?? <String>{},
       syncedChapterNumbers = syncedChapterNumbers ?? <int>{},
       mediaGenerationChapterNumbers = mediaGenerationChapterNumbers ?? <int>{};

  String get fullStoryText => chapters.map((c) => c.text).join('\n\n');

  String? get selectedHeroCharacterKey {
    final override = characterOverrides['hero']?.trim() ?? '';
    if (override.isNotEmpty) return override;
    for (final member in storyCast) {
      if (_isHeroRole(member.role) && member.characterKey.trim().isNotEmpty) {
        return member.characterKey.trim();
      }
    }
    return null;
  }

  bool get hasReachedEnding =>
      persistedCompleted ||
      (chapters.isNotEmpty &&
          chapters.last.text.trim().isNotEmpty &&
          allChoicesMade.isNotEmpty &&
          !(dbStoryId != null &&
              runtimeState == null &&
              currentChapter < 8 &&
              !storyId.startsWith('mock_')) &&
          choices.isEmpty);

  List<StoryChoiceEmotion> get choiceEmotionHistory {
    final history = <StoryChoiceEmotion>[];
    for (final chapter in chapters) {
      final choice = chapter.choiceMade?.trim() ?? '';
      if (choice.isEmpty) continue;
      history.add(
        StoryChoiceEmotion(
          step: history.length + 1,
          choice: choice,
          emotion: chapter.selectedChoiceEmotion,
        ),
      );
    }

    for (var index = history.length; index < allChoicesMade.length; index++) {
      final choice = allChoicesMade[index].trim();
      if (choice.isNotEmpty) {
        history.add(
          StoryChoiceEmotion(step: history.length + 1, choice: choice),
        );
      }
    }
    return history;
  }

  List<StoryCastMember> get effectiveStoryCast {
    final heroOverride = characterOverrides['hero']?.trim() ?? '';
    if (storyCast.isNotEmpty) {
      final hasHeroRole = storyCast.any((member) => _isHeroRole(member.role));
      return storyCast
          .asMap()
          .entries
          .map((entry) {
            final member = entry.value;
            final isHero =
                _isHeroRole(member.role) || (!hasHeroRole && entry.key == 0);
            final role = isHero && !_isHeroRole(member.role)
                ? 'hero'
                : member.role;
            final applyOverride = isHero && heroOverride.isNotEmpty;
            return StoryCastMember(
              role: role,
              name: member.name,
              characterKey: applyOverride ? heroOverride : member.characterKey,
              profileName: applyOverride
                  ? CharacterProfileCatalog.defaultNameFor(heroOverride)
                  : member.profileName,
              sourceDescription: member.sourceDescription,
            );
          })
          .toList(growable: false);
    }
    final entries = characters.entries
        .where(
          (entry) =>
              entry.key.toLowerCase() != 'key_item' &&
              entry.value.trim().isNotEmpty,
        )
        .toList(growable: false);
    final cast = entries
        .asMap()
        .entries
        .map((indexedEntry) {
          final entry = indexedEntry.value;
          final isRoleKey = _isStoryRoleKey(entry.key);
          final role = isRoleKey
              ? entry.key
              : indexedEntry.key == 0
              ? 'hero'
              : 'character';
          final member = StoryCastMember.fromCharacter(
            role,
            entry.value,
            nameHint: isRoleKey ? null : entry.key,
          );
          final override = _isHeroRole(role)
              ? heroOverride
              : characterOverrides[entry.key.toLowerCase()]?.trim() ?? '';
          if (override.isEmpty) return member;
          return StoryCastMember(
            role: member.role,
            name: member.name,
            characterKey: override,
            profileName: CharacterProfileCatalog.defaultNameFor(override),
            sourceDescription: member.sourceDescription,
          );
        })
        .toList(growable: false);
    if (cast.isNotEmpty || heroOverride.isEmpty) return cast;
    final profileName = CharacterProfileCatalog.defaultNameFor(heroOverride);
    return [
      StoryCastMember(
        role: 'hero',
        name: profileName ?? '주인공',
        characterKey: heroOverride,
        profileName: profileName,
      ),
    ];
  }

  EmotionAnalysis? emotionForChoice(String choice) {
    for (final option in choiceOptions) {
      if (option.text == choice) return option.emotion;
    }
    return null;
  }

  factory StorySession.fromDatabaseJson(Map<String, dynamic> json) {
    final dbStoryId = json['id']?.toString();
    final rawScenes = json['scenes'] as List? ?? const [];
    final chapters = rawScenes
        .whereType<Map<String, dynamic>>()
        .map(
          (scene) => StoryChapter(
            chapter: (scene['step_number'] as num?)?.toInt() ?? 1,
            text:
                scene['story_text']?.toString() ??
                scene['content']?.toString() ??
                '',
            choiceMade:
                scene['choice_made']?.toString() ??
                scene['user_choice']?.toString(),
            offeredChoices:
                ((scene['offered_choices'] as List?) ??
                        (scene['options'] as List?) ??
                        const [])
                    .map((option) {
                      if (option is Map) {
                        return option['text']?.toString() ?? '';
                      }
                      return option.toString();
                    })
                    .map((text) => text.trim())
                    .where((text) => text.isNotEmpty)
                    .take(5)
                    .toList(growable: false),
            imageUrl: scene['image_url']?.toString(),
            videoUrl: scene['video_url']?.toString(),
            mediaJobId: scene['media_job_id']?.toString(),
            mediaStatus: scene['media_status']?.toString(),
            mediaError: scene['media_error']?.toString(),
            sceneContract: scene['scene_contract'] is Map
                ? Map<String, dynamic>.from(scene['scene_contract'] as Map)
                : null,
            createdAt: DateTime.tryParse(scene['created_at']?.toString() ?? ''),
            storyEmotion: scene['story_emotion'] is Map
                ? EmotionAnalysis.fromJson(
                    Map<String, dynamic>.from(scene['story_emotion'] as Map),
                  )
                : null,
            selectedChoiceEmotion: scene['selected_choice_emotion'] is Map
                ? EmotionAnalysis.fromJson(
                    Map<String, dynamic>.from(
                      scene['selected_choice_emotion'] as Map,
                    ),
                  )
                : null,
          ),
        )
        .where((chapter) => chapter.text.trim().isNotEmpty)
        .toList();

    final rawVocab = json['vocab'] as List? ?? const [];
    final vocab = rawVocab
        .whereType<Map<String, dynamic>>()
        .map(VocabWord.fromJson)
        .where((word) => word.hard.trim().isNotEmpty)
        .toList();

    final choicesMade = chapters
        .map((chapter) => chapter.choiceMade?.trim())
        .whereType<String>()
        .where((choice) => choice.isNotEmpty)
        .toList();
    final rawCharacters = json['characters'];
    final characters = rawCharacters is Map
        ? rawCharacters.map(
            (key, value) => MapEntry(key.toString(), value.toString()),
          )
        : <String, String>{};
    final rawCharacterOverrides = json['character_overrides'];
    final characterOverrides = rawCharacterOverrides is Map
        ? rawCharacterOverrides.map(
            (key, value) => MapEntry(key.toString(), value.toString()),
          )
        : <String, String>{};
    final rawStoryCast = json['story_cast'];
    final storyCast = rawStoryCast is List
        ? rawStoryCast
              .whereType<Map>()
              .map(
                (item) => StoryCastMember.fromJson(
                  item.map((key, value) => MapEntry(key.toString(), value)),
                ),
              )
              .where((member) => member.role.isNotEmpty)
              .toList()
        : <StoryCastMember>[];

    final syncedKeys = vocab
        .map((word) => '${word.hard}|${word.easy}|${word.definition}')
        .toSet();
    final syncedChapterNumbers = chapters
        .map((chapter) => chapter.chapter)
        .toSet();
    // Only active media requests belong here. Completed videos should not
    // block a later manual render after restoring the story from the server.
    final mediaGenerationChapterNumbers = <int>{};

    final pendingChoices = (json['pending_choices'] as List? ?? const [])
        .map((item) => item.toString())
        .where((item) => item.trim().isNotEmpty)
        .toList();
    final pendingEmotions =
        json['pending_choice_emotions'] as List? ?? const [];

    return StorySession(
      storyId: json['ai_story_id']?.toString().trim().isNotEmpty == true
          ? json['ai_story_id'].toString()
          : dbStoryId == null || dbStoryId.isEmpty
          ? 'db_${DateTime.now().microsecondsSinceEpoch}'
          : 'db_$dbStoryId',
      dbStoryId: dbStoryId,
      assembledVideoUrl: json['assembled_video_url']?.toString(),
      assembledVideoStatus:
          json['assembled_video_status']?.toString() ??
          (json['assembled_video_url']?.toString().trim().isNotEmpty == true
              ? 'completed'
              : null),
      assembledVideoError: json['assembled_video_error']?.toString(),
      persistedCompleted:
          json['completed'] == true ||
          json['generation_status']?.toString() == 'completed' ||
          json['status']?.toString() == 'completed',
      isCommunityShared: json['is_shared'] == true,
      runtimeState: json['runtime_state']?.toString(),
      storedPlan: json['story_plan'] is Map
          ? Map<String, dynamic>.from(json['story_plan'] as Map)
          : null,
      genre: json['genre']?.toString() ?? '동화',
      age: json['age']?.toString() ?? json['target_age']?.toString() ?? '',
      initialPrompt: json['title']?.toString().trim().isNotEmpty == true
          ? json['title'].toString()
          : json['prompt']?.toString() ?? '제목 없는 동화',
      chapters: chapters,
      choices: pendingChoices,
      choiceOptions: List.generate(pendingChoices.length, (index) {
        final rawEmotion = index < pendingEmotions.length
            ? pendingEmotions[index]
            : null;
        return ChoiceOption(
          text: pendingChoices[index],
          emotion: rawEmotion is Map
              ? EmotionAnalysis.fromJson(
                  rawEmotion.map(
                    (key, value) => MapEntry(key.toString(), value),
                  ),
                )
              : null,
        );
      }),
      candidateVocab: const [],
      vocab: vocab,
      characters: characters,
      characterOverrides: characterOverrides,
      storyCast: storyCast,
      allChoicesMade: choicesMade,
      currentChapter: chapters.fold<int>(
        0,
        (max, chapter) => chapter.chapter > max ? chapter.chapter : max,
      ),
      readProgress:
          (json['read_progress'] as num?)?.toInt() ??
          chapters.fold<int>(
            1,
            (max, chapter) => chapter.chapter > max ? chapter.chapter : max,
          ),
      createdAt: DateTime.tryParse(json['created_at']?.toString() ?? ''),
      syncedVocabKeys: syncedKeys,
      syncedChapterNumbers: syncedChapterNumbers,
      mediaGenerationChapterNumbers: mediaGenerationChapterNumbers,
    );
  }
}

class PsychResult {
  final String type;
  final String description;
  final Map<String, int> traits;
  final List<String> dominantEmotions;
  final List<String> choiceInsights;
  final List<String> caregiverPrompts;
  final String analysisCaution;

  PsychResult({
    required this.type,
    required this.description,
    required this.traits,
    this.dominantEmotions = const [],
    this.choiceInsights = const [],
    this.caregiverPrompts = const [],
    this.analysisCaution = '동화 속 선택을 바탕으로 한 대화용 해설이며 심리검사가 아닙니다.',
  });

  factory PsychResult.fromJson(Map<String, dynamic> json) {
    final rawInsights = json['choice_insights'] as List? ?? const [];
    return PsychResult(
      type: json['type']?.toString() ?? '탐험가',
      description: json['description']?.toString() ?? '',
      traits: const {},
      dominantEmotions: (json['dominant_emotions'] as List? ?? const [])
          .map((item) => item.toString())
          .where((item) => item.trim().isNotEmpty)
          .toList(),
      choiceInsights: rawInsights
          .map((item) {
            if (item is Map) {
              return item['analysis']?.toString() ??
                  item['insight']?.toString() ??
                  '';
            }
            return item.toString();
          })
          .where((item) => item.trim().isNotEmpty)
          .toList(),
      caregiverPrompts: (json['caregiver_prompts'] as List? ?? const [])
          .map((item) => item.toString().trim())
          .where((item) => item.isNotEmpty)
          .toList(),
      analysisCaution:
          json['analysis_caution']?.toString().trim().isNotEmpty == true
          ? json['analysis_caution'].toString().trim()
          : '동화 속 선택을 바탕으로 한 대화용 해설이며 심리검사가 아닙니다.',
    );
  }
}

class CommunityComment {
  final String id;
  final String authorName;
  final String? authorAccountId;
  final String? authorProfileImageUrl;
  final String content;
  final DateTime createdAt;

  CommunityComment({
    required this.id,
    required this.authorName,
    required this.content,
    required this.createdAt,
    this.authorAccountId,
    this.authorProfileImageUrl,
  });

  factory CommunityComment.fromJson(Map<String, dynamic> json) {
    return CommunityComment(
      id: json['id']?.toString() ?? '',
      authorName: json['author_name']?.toString() ?? '동화 친구',
      authorAccountId: json['author_account_id']?.toString(),
      authorProfileImageUrl: json['author_profile_image_url']?.toString(),
      content: json['content']?.toString() ?? '',
      createdAt:
          DateTime.tryParse(json['created_at']?.toString() ?? '') ??
          DateTime.now(),
    );
  }
}

class CommunityPost {
  final String id;
  final String? storyId;
  final String authorName;
  final String? authorAccountId;
  final String? authorProfileImageUrl;
  final String genre;
  final String title;
  final String preview;
  final String fullText;
  final String storyEmoji;
  final DateTime createdAt;
  final int viewCount;
  final int likeCount;
  final List<String> likedBy;
  final bool isScrapped;
  final List<CommunityComment> comments;

  CommunityPost({
    required this.id,
    this.storyId,
    required this.authorName,
    required this.genre,
    required this.title,
    required this.preview,
    required this.fullText,
    required this.storyEmoji,
    required this.createdAt,
    required this.viewCount,
    required this.likeCount,
    this.likedBy = const [],
    required this.comments,
    this.authorAccountId,
    this.authorProfileImageUrl,
    this.isScrapped = false,
  });

  int get commentCount => comments.length;

  bool isLikedBy(String? accountId) {
    final normalized = accountId?.trim();
    if (normalized == null || normalized.isEmpty) return false;
    return likedBy.contains(normalized);
  }

  CommunityPost copyWith({bool? isScrapped}) => CommunityPost(
    id: id,
    storyId: storyId,
    authorName: authorName,
    authorAccountId: authorAccountId,
    authorProfileImageUrl: authorProfileImageUrl,
    genre: genre,
    title: title,
    preview: preview,
    fullText: fullText,
    storyEmoji: storyEmoji,
    createdAt: createdAt,
    viewCount: viewCount,
    likeCount: likeCount,
    likedBy: likedBy,
    comments: comments,
    isScrapped: isScrapped ?? this.isScrapped,
  );

  factory CommunityPost.fromJson(Map<String, dynamic> json) {
    final rawComments = json['comments'] as List? ?? const [];
    final rawLikedBy = json['liked_by'] as List? ?? const [];
    return CommunityPost(
      id: json['id']?.toString() ?? '',
      storyId: json['story_id']?.toString(),
      authorName: json['author_name']?.toString() ?? '동화 친구',
      authorAccountId: json['author_account_id']?.toString(),
      authorProfileImageUrl: json['author_profile_image_url']?.toString(),
      genre: json['genre']?.toString() ?? '동화',
      title: json['title']?.toString() ?? '제목 없는 동화',
      preview: json['preview']?.toString() ?? '',
      fullText: json['full_text']?.toString() ?? '',
      storyEmoji: json['story_emoji']?.toString() ?? '📖',
      createdAt:
          DateTime.tryParse(json['created_at']?.toString() ?? '') ??
          DateTime.now(),
      viewCount: (json['view_count'] as num?)?.toInt() ?? 0,
      likeCount: (json['like_count'] as num?)?.toInt() ?? 0,
      likedBy: rawLikedBy.map((item) => item.toString()).toList(),
      isScrapped: json['is_scrapped'] as bool? ?? false,
      comments: rawComments
          .map((e) => CommunityComment.fromJson(e as Map<String, dynamic>))
          .toList(),
    );
  }
}
