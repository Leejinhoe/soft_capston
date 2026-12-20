import 'dart:async';
import 'dart:typed_data';

import 'package:audioplayers/audioplayers.dart';
import 'package:flutter/material.dart';
import 'package:record/record.dart';

import 'app_theme.dart';
import 'services/db_service.dart';
import 'widgets/voice_name_dialog.dart';

class VoiceManagementPage extends StatefulWidget {
  const VoiceManagementPage({super.key});

  @override
  State<VoiceManagementPage> createState() => _VoiceManagementPageState();
}

class _VoiceManagementPageState extends State<VoiceManagementPage> {
  final AudioRecorder _recorder = AudioRecorder();
  final AudioPlayer _player = AudioPlayer();
  final BytesBuilder _pcm = BytesBuilder(copy: false);
  StreamSubscription<Uint8List>? _subscription;
  Timer? _timer;
  List<Map<String, String>> _samples = [];
  String _selectedId = 'default';
  String? _replacingId;
  String? _status;
  bool _loading = true;
  bool _busy = false;
  bool _recording = false;
  bool _recordingFailed = false;
  int _seconds = 0;

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  @override
  void dispose() {
    _timer?.cancel();
    _subscription?.cancel();
    _recorder.dispose();
    _player.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    try {
      final result = await DbService.listVoiceSamples();
      if (!mounted) return;
      setState(() {
        _samples = (result['items'] as List? ?? const [])
            .whereType<Map>()
            .map(
              (item) => {
                'id': item['id']?.toString() ?? '',
                'name': item['name']?.toString() ?? '녹음',
              },
            )
            .where((item) => item['id']!.isNotEmpty)
            .toList();
        _selectedId = result['selected_id']?.toString() ?? 'default';
        _loading = false;
      });
    } catch (_) {
      if (mounted) {
        setState(() {
          _loading = false;
          _status = '목소리 목록을 불러오지 못했어요. 다시 시도해 주세요.';
        });
      }
    }
  }

  Uint8List _wav(Uint8List pcm) {
    final result = Uint8List(44 + pcm.length);
    final data = ByteData.sublistView(result);
    void ascii(int offset, String text) {
      for (var i = 0; i < text.length; i++) {
        data.setUint8(offset + i, text.codeUnitAt(i));
      }
    }

    ascii(0, 'RIFF');
    data.setUint32(4, 36 + pcm.length, Endian.little);
    ascii(8, 'WAVE');
    ascii(12, 'fmt ');
    data.setUint32(16, 16, Endian.little);
    data.setUint16(20, 1, Endian.little);
    data.setUint16(22, 1, Endian.little);
    data.setUint32(24, 24000, Endian.little);
    data.setUint32(28, 48000, Endian.little);
    data.setUint16(32, 2, Endian.little);
    data.setUint16(34, 16, Endian.little);
    ascii(36, 'data');
    data.setUint32(40, pcm.length, Endian.little);
    result.setRange(44, result.length, pcm);
    return result;
  }

  Future<void> _startRecording({String? replaceId}) async {
    if (_busy || _recording) return;
    setState(() {
      _busy = true;
      _status = '마이크 권한을 확인하고 있어요.';
    });
    try {
      if (!await _recorder.hasPermission()) {
        throw Exception('마이크 권한이 필요해요.');
      }
      await _player.stop();
      _pcm.clear();
      _recordingFailed = false;
      final stream = await _recorder.startStream(
        const RecordConfig(
          encoder: AudioEncoder.pcm16bits,
          sampleRate: 24000,
          numChannels: 1,
        ),
      );
      if (!mounted) {
        await _recorder.stop();
        return;
      }
      _subscription = stream.listen(
        _pcm.add,
        onError: (Object _) {
          _recordingFailed = true;
          if (mounted) {
            setState(() => _status = '녹음 중 오류가 발생했어요. 녹음을 마친 뒤 다시 시도해 주세요.');
          }
        },
      );
      setState(() {
        _recording = true;
        _replacingId = replaceId;
        _seconds = 0;
        _status = '아래 문장을 3초 이상 읽어 주세요.';
      });
      _timer = Timer.periodic(const Duration(seconds: 1), (_) {
        if (!mounted || !_recording) return;
        setState(() => _seconds++);
        if (_seconds >= 20) unawaited(_stopRecording());
      });
    } catch (error) {
      if (mounted) setState(() => _status = '녹음을 시작하지 못했어요: $error');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _stopRecording() async {
    if (!_recording || _busy) return;
    _timer?.cancel();
    setState(() => _busy = true);
    try {
      await _recorder.stop();
      await _subscription?.cancel();
      _subscription = null;
      final pcm = _pcm.takeBytes();
      if (mounted) setState(() => _recording = false);
      if (_recordingFailed) {
        throw Exception('녹음 중 오류가 발생했어요. 다시 녹음해 주세요.');
      }
      if (pcm.length < 24000 * 2 * 3) {
        throw Exception('목소리를 3초 이상 녹음해 주세요.');
      }
      final wav = _wav(pcm);
      final replaceId = _replacingId;
      if (!mounted) return;
      if (replaceId != null) {
        await DbService.replaceVoiceSampleAudio(replaceId, wav);
      } else {
        final name = await showVoiceNameDialog(
          context,
          initialName: '내 목소리 ${_samples.length + 1}',
        );
        if (!mounted) return;
        if (name == null) {
          setState(() => _status = '녹음 저장을 취소했어요.');
          return;
        }
        final id = await DbService.addVoiceSample(wav, name);
        try {
          await DbService.selectVoiceSample(id);
        } catch (_) {
          await _load();
          if (mounted) {
            setState(() => _status = '녹음은 저장됐지만 선택하지 못했어요. 목록에서 다시 선택해 주세요.');
          }
          return;
        }
      }
      if (!mounted) return;
      setState(
        () => _status = replaceId == null ? '목소리를 저장하고 선택했어요.' : '녹음을 변경했어요.',
      );
      await _load();
    } catch (error) {
      if (mounted) {
        setState(() {
          _recording = false;
          _status = '녹음을 저장하지 못했어요: $error';
        });
      }
    } finally {
      if (mounted) {
        setState(() {
          _busy = false;
          _replacingId = null;
        });
      }
    }
  }

  Future<void> _rename(Map<String, String> sample) async {
    final name = await showVoiceNameDialog(
      context,
      initialName: sample['name'] ?? '',
      title: '목소리 이름 변경',
    );
    if (!mounted || name == null || name == sample['name']) return;
    setState(() => _busy = true);
    try {
      await DbService.renameVoiceSample(sample['id']!, name);
      await _load();
      if (mounted) setState(() => _status = '목소리 이름을 변경했어요.');
    } catch (_) {
      if (mounted) setState(() => _status = '목소리 이름을 변경하지 못했어요.');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _select(String id) async {
    setState(() => _busy = true);
    try {
      await DbService.selectVoiceSample(id);
      if (mounted) {
        setState(() {
          _selectedId = id;
          _status = id == 'default' ? '기본 목소리를 선택했어요.' : '이 목소리를 선택했어요.';
        });
      }
    } catch (_) {
      if (mounted) setState(() => _status = '목소리를 선택하지 못했어요.');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _delete(Map<String, String> sample) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: const Text('목소리 삭제'),
        content: Text('${sample['name']} 녹음을 삭제할까요?'),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(dialogContext, false),
            child: const Text('취소'),
          ),
          TextButton(
            onPressed: () => Navigator.pop(dialogContext, true),
            child: const Text('삭제'),
          ),
        ],
      ),
    );
    if (!mounted || confirmed != true) return;
    setState(() => _busy = true);
    try {
      await DbService.deleteVoiceSampleById(sample['id']!);
      await _load();
      if (mounted) setState(() => _status = '목소리를 삭제했어요.');
    } catch (_) {
      if (mounted) setState(() => _status = '목소리를 삭제하지 못했어요.');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _preview(String id) async {
    setState(() => _busy = true);
    try {
      final wav = await DbService.loadVoiceSampleById(id);
      await _player.play(BytesSource(wav, mimeType: 'audio/wav'));
    } catch (_) {
      if (mounted) setState(() => _status = '녹음을 재생하지 못했어요.');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: AppColors.pageBackground,
      appBar: AppBar(title: const Text('내 목소리 관리')),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 800),
          child: ListView(
            padding: const EdgeInsets.all(24),
            children: [
              const Text(
                '동화를 읽어줄 목소리',
                style: TextStyle(
                  color: Colors.white,
                  fontSize: 24,
                  fontWeight: FontWeight.bold,
                ),
              ),
              const SizedBox(height: 8),
              const Text(
                '녹음은 내 계정에 저장돼요. 3~20초 동안 또렷하고 조용한 곳에서 읽어 주세요.',
                style: TextStyle(color: Colors.white70),
              ),
              const SizedBox(height: 12),
              const Text(
                '안녕하세요. 저는 따뜻한 목소리로 동화를 읽어요. 별빛이 반짝이는 숲에서 작은 토끼가 용기를 냈어요.',
                style: TextStyle(color: Colors.white70, height: 1.5),
              ),
              const SizedBox(height: 18),
              FilledButton.icon(
                onPressed: _busy
                    ? null
                    : _recording
                    ? _stopRecording
                    : () => _startRecording(),
                icon: Icon(_recording ? Icons.stop : Icons.mic),
                label: Text(_recording ? '녹음 완료 ($_seconds/20초)' : '새 목소리 녹음'),
              ),
              if (_status != null)
                Padding(
                  padding: const EdgeInsets.only(top: 12),
                  child: Text(
                    _status!,
                    style: const TextStyle(color: Colors.white70),
                  ),
                ),
              const SizedBox(height: 24),
              if (_loading)
                const Center(child: CircularProgressIndicator())
              else ...[
                ListTile(
                  title: const Text(
                    '기본 목소리',
                    style: TextStyle(color: Colors.white),
                  ),
                  trailing: _selectedId == 'default'
                      ? const Icon(Icons.check_circle, color: AppColors.teal)
                      : null,
                  onTap: _busy || _recording ? null : () => _select('default'),
                ),
                if (_samples.isEmpty)
                  const Padding(
                    padding: EdgeInsets.symmetric(vertical: 20),
                    child: Text(
                      '저장한 목소리가 없어요.',
                      style: TextStyle(color: Colors.white70),
                    ),
                  ),
                for (final sample in _samples)
                  Card(
                    color: AppColors.pageSurface,
                    child: Padding(
                      padding: const EdgeInsets.all(12),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          ListTile(
                            contentPadding: EdgeInsets.zero,
                            title: Text(
                              sample['name']!,
                              style: const TextStyle(color: Colors.white),
                            ),
                            trailing: _selectedId == sample['id']
                                ? const Icon(
                                    Icons.check_circle,
                                    color: AppColors.teal,
                                  )
                                : null,
                            onTap: _busy || _recording
                                ? null
                                : () => _select(sample['id']!),
                          ),
                          Wrap(
                            spacing: 8,
                            runSpacing: 4,
                            children: [
                              TextButton.icon(
                                onPressed: _busy || _recording
                                    ? null
                                    : () => _preview(sample['id']!),
                                icon: const Icon(Icons.play_arrow),
                                label: const Text('듣기'),
                              ),
                              TextButton.icon(
                                onPressed: _busy || _recording
                                    ? null
                                    : () => _rename(sample),
                                icon: const Icon(Icons.edit_outlined),
                                label: const Text('이름 변경'),
                              ),
                              TextButton.icon(
                                onPressed: _busy || _recording
                                    ? null
                                    : () => _startRecording(
                                        replaceId: sample['id'],
                                      ),
                                icon: const Icon(Icons.mic_outlined),
                                label: const Text('다시 녹음'),
                              ),
                              TextButton.icon(
                                onPressed: _busy || _recording
                                    ? null
                                    : () => _delete(sample),
                                icon: const Icon(Icons.delete_outline),
                                label: const Text('삭제'),
                              ),
                            ],
                          ),
                        ],
                      ),
                    ),
                  ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}
