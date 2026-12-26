package app.instsave;

import android.media.MediaCodec;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMuxer;

import java.io.File;
import java.io.IOException;
import java.nio.ByteBuffer;

/** 따로 받은 영상과 소리를 다시 압축하지 않고 mp4 하나로 합칩니다(유튜브 고화질은 둘이 나뉘어 있음). 화질은 그대로입니다. */
final class Muxer {
    private Muxer() {}

    static void merge(File video, File audio, File out) throws IOException {
        MediaExtractor[] in = {new MediaExtractor(), new MediaExtractor()};
        MediaMuxer muxer = null;
        try {
            in[0].setDataSource(video.getPath());
            in[1].setDataSource(audio.getPath());
            muxer = new MediaMuxer(out.getPath(), MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            int[] track = {add(muxer, in[0], "video/"), add(muxer, in[1], "audio/")};
            muxer.start();
            ByteBuffer buffer = ByteBuffer.allocateDirect(1 << 20);
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            while (true) {
                long v = in[0].getSampleTime();
                long a = in[1].getSampleTime();
                if (v < 0 && a < 0) {
                    break;
                }
                int i = a < 0 || (v >= 0 && v <= a) ? 0 : 1; // 시간 순서대로 번갈아 넣습니다
                long size = in[i].getSampleSize();
                if (size > buffer.capacity()) {
                    buffer = ByteBuffer.allocateDirect((int) size * 2);
                }
                buffer.clear();
                int n = in[i].readSampleData(buffer, 0);
                boolean key = (in[i].getSampleFlags() & MediaExtractor.SAMPLE_FLAG_SYNC) != 0;
                info.set(0, n, in[i].getSampleTime(), key ? MediaCodec.BUFFER_FLAG_KEY_FRAME : 0);
                muxer.writeSampleData(track[i], buffer, info);
                in[i].advance();
            }
            muxer.stop();
        } catch (IllegalStateException | IllegalArgumentException e) {
            throw new IOException("영상과 소리를 합치지 못했어요 (" + e + ")", e);
        } finally {
            in[0].release();
            in[1].release();
            if (muxer != null) {
                muxer.release();
            }
        }
    }

    private static int add(MediaMuxer muxer, MediaExtractor in, String kind) throws IOException {
        for (int i = 0; i < in.getTrackCount(); i++) {
            MediaFormat format = in.getTrackFormat(i);
            String mime = format.getString(MediaFormat.KEY_MIME);
            if (mime != null && mime.startsWith(kind)) {
                in.selectTrack(i);
                return muxer.addTrack(format);
            }
        }
        throw new IOException("받은 파일에 " + kind + " 트랙이 없어요");
    }
}
