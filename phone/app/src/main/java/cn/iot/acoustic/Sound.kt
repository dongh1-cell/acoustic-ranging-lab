package cn.iot.acoustic

import android.content.Context
import android.media.*
import android.os.Process
import android.os.SystemClock
import java.util.concurrent.CancellationException
import kotlin.math.*

internal class Sound(ctx: Context, ms: Int, gain: Double, requested: String) {
    private val lock=Object()
    // Ring buffer holds 8 s of 48 kHz mono PCM (ShortArray), large enough that
    // a 6.14 s tracking burst fits entirely without wrapping past the read cursor.
    private val ring=ShortArray(FS*8)
    private var end=0L
    @Volatile private var alive=true
    @Volatile private var failure=""
    @Volatile var gaps=0; private set
    val up=Chirp(ms,true)
    val down=Chirp(ms,false)
    val fastUp=Chirp(8,true)
    val fastDown=Chirp(8,false)
    val sync=Chirp(16,true,2800.0,3800.0)
    val sourceName: String
    val recordingBufferFrames: Int
    private val record: AudioRecord
    private val track: AudioTrack
    private val thread: Thread

    init {
        val service=ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val raw=service.getProperty(AudioManager.PROPERTY_SUPPORT_AUDIO_SOURCE_UNPROCESSED)=="true"
        // Source priority: UNPROCESSED (raw ADC, no AGC/noise suppression) is best for
        // acoustic ranging; fall back to VOICE_RECOGNITION (echo-cancel disabled) then MIC.
        val sources=when(requested) {
            "mic" -> listOf(MediaRecorder.AudioSource.MIC)
            "voice" -> listOf(MediaRecorder.AudioSource.VOICE_RECOGNITION)
            "raw" -> listOf(MediaRecorder.AudioSource.UNPROCESSED)
            else -> (if(raw) listOf(MediaRecorder.AudioSource.UNPROCESSED) else emptyList())+
                    listOf(MediaRecorder.AudioSource.VOICE_RECOGNITION,MediaRecorder.AudioSource.MIC)
        }
        val inSize=AudioRecord.getMinBufferSize(FS,AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT)
        require(inSize>0) {"手机不支持 48 kHz 单声道录音"}
        var input: AudioRecord?=null
        var source=""
        for (id in sources) {
            val candidate=try { AudioRecord(id,FS,AudioFormat.CHANNEL_IN_MONO,AudioFormat.ENCODING_PCM_16BIT,max(8192,inSize*2)) }
                          catch (_: IllegalArgumentException) { continue }
            if (candidate.state==AudioRecord.STATE_INITIALIZED) {
                input=candidate
                source=when(id){MediaRecorder.AudioSource.UNPROCESSED->"UNPROCESSED";MediaRecorder.AudioSource.VOICE_RECOGNITION->"VOICE_RECOGNITION";else->"MIC"}
                break
            }
            candidate.release()
        }
        record=input?:error("手机麦克风初始化失败，请检查权限或切换录音源")
        sourceName=source
        recordingBufferFrames = record.bufferSizeInFrames
        // A read stall longer than 75 % of the AudioRecord buffer means samples were
        // dropped before we could read them; count it as a gap so the protocol can
        // detect the discontinuity and re-acquire an absolute fix.
        val readGapLimitMs = min(180.0, .75 * recordingBufferFrames * 1000 / FS)
        var player: AudioTrack?=null
        try {
            val data=down.waveform(gain)
            // Static mode AudioTrack: the reply waveform is loaded once and replayed
            // via reloadStaticData()+play() on every measurement round.  This avoids
            // streaming latency jitter that would add noise to the b_down timestamp.
            val output=AudioTrack.Builder().setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA).setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build())
                .setAudioFormat(AudioFormat.Builder().setSampleRate(FS).setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build()).setBufferSizeInBytes(data.size*2)
                .setTransferMode(AudioTrack.MODE_STATIC).build()
            player=output
            require(output.write(data,0,data.size)==data.size) {"手机应答音写入失败"}
            service.getDevices(AudioManager.GET_DEVICES_OUTPUTS).firstOrNull{it.type==AudioDeviceInfo.TYPE_BUILTIN_SPEAKER}?.let{output.setPreferredDevice(it)}
            service.getDevices(AudioManager.GET_DEVICES_INPUTS).firstOrNull{it.type==AudioDeviceInfo.TYPE_BUILTIN_MIC}?.let{record.setPreferredDevice(it)}
            record.startRecording()
            check(record.recordingState==AudioRecord.RECORDSTATE_RECORDING) {"手机麦克风未开始录音"}
            track=output
        } catch (e: Exception) {
            player?.release(); record.release(); throw e
        }
        thread=Thread({
            Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO)
            val samples=ShortArray(240)
            var last=SystemClock.elapsedRealtime()
            try {
                while(alive) {
                    val n=record.read(samples,0,samples.size,AudioRecord.READ_BLOCKING)
                    if (n<=0) { if (alive) error("手机录音错误 $n"); break }
                    val now=SystemClock.elapsedRealtime()
                    // A long read stall can exhaust the AudioRecord buffer.
                    if (now-last > readGapLimitMs) gaps++
                    last=now
                    synchronized(lock) {
                        val pos=(end%ring.size).toInt()
                        val a=min(n,ring.size-pos)
                        samples.copyInto(ring,pos,0,a)
                        if(a<n) samples.copyInto(ring,0,a,n)
                        end+=n
                        lock.notifyAll()
                    }
                }
            } catch(e: Exception) { failure=e.message?:"手机录音中断" }
            finally { synchronized(lock){lock.notifyAll()} }
        },"mic-pcm").apply{start()}
    }

    fun mark(): Long = synchronized(lock){end}
    fun slice(first: Long, last: Long): ShortArray = synchronized(lock) {
        require(first>=max(0L,end-ring.size)) {"手机录音缓冲已覆盖"}
        val n=(min(last,end)-first).coerceAtLeast(0).toInt()
        val pos=(first%ring.size).toInt()
        val a=min(n,ring.size-pos)
        ShortArray(n).also{ring.copyInto(it,0,pos,pos+a); if(a<n) ring.copyInto(it,a,0,n-a)}
    }
    fun find(template: Chirp, low: Long, high: Long, timeoutMs: Long, active: ()->Boolean): Peak? {
        var cursor=max(0L,low)
        val until=SystemClock.elapsedRealtime()+timeoutMs
        while(cursor<=high && SystemClock.elapsedRealtime()<until) {
            if (!alive || !active()) throw CancellationException()
            check(failure.isEmpty()){failure}
            val available=synchronized(lock) {
                if(end<cursor+template.n+PEAK_LOOKAHEAD+12) lock.wait(8)
                end
            }
            val stop=min(high+6,available-template.n-PEAK_LOOKAHEAD)
            if(stop<cursor+3) continue
            val peak=template.detect(slice(cursor,stop+template.n+PEAK_LOOKAHEAD),cursor)
            if(peak!=null && peak.sample>=low && peak.sample<=min(high,stop)) return peak
            if(stop>high) break
            cursor=max(cursor+1,stop-8)
        }
        return null
    }
    @Synchronized fun respond() {
        check(alive) {"采音已停止"}
        if(track.playState!=AudioTrack.PLAYSTATE_STOPPED) track.stop()
        check(track.reloadStaticData()==AudioTrack.SUCCESS) {"手机应答音重置失败"}
        track.play()
    }
    fun close() {
        alive=false
        try { record.stop() } catch (_:Exception) {}
        synchronized(lock){lock.notifyAll()}
        thread.join(900)
        synchronized(this){try { track.stop() } catch (_:Exception) {};track.release()}
        record.release()
    }
}
