package cn.iot.acoustic

import android.os.Build
import android.os.SystemClock
import android.util.Base64
import org.json.JSONObject
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CancellationException
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicLong
import kotlin.math.*

internal class TargetClient(private val ui: MainActivity) {
    private val dsp=Executors.newSingleThreadExecutor()
    private val out=LinkedBlockingQueue<String>(256)
    private val epoch=AtomicLong()
    private val sock=Socket()
    @Volatile private var sid=""
    @Volatile private var closed=false
    @Volatile private var stopping=false
    @Volatile private var mode=""
    @Volatile private var selectedSource="auto"
    private var sound: Sound?=null      // owned by the DSP executor
    private var writer: Thread?=null
    private var sessionStart=0L          // owned by the UI thread
    private var displayed=0             // owned by the UI thread
    private val displayedSlots = HashSet<Pair<Int, Int>>() // owned by the UI thread
    private fun now()=SystemClock.elapsedRealtimeNanos()
    private fun post(action:()->Unit) { ui.runOnUiThread { if(ui.client===this) action() } }
    private fun send(type: String,vararg fields: Pair<String,Any?>) {
        val m=JSONObject().put("t",type)
        for((k,v) in fields) if(v!=null) m.put(k,v)
        if(!closed && !out.offer(m.toString())) disconnect()
    }

    fun connect(host: String) {
        Thread({
            var reason="已断开连接"
            var welcomed=false
            try {
                sock.connect(InetSocketAddress(host,48765),4500)
                sock.soTimeout=5000
                sock.tcpNoDelay=true
                writer=Thread({
                    try {
                        val w=sock.getOutputStream().bufferedWriter(Charsets.UTF_8)
                        while(!closed){w.write(out.take());w.newLine();w.flush()}
                    } catch(_:Exception){try{sock.close()}catch(_:Exception){}}
                },"control-output").apply{start()}
                send("hello","v" to 1,"heartbeat" to true,"device" to (Build.MANUFACTURER+" "+Build.MODEL))
                val input=sock.getInputStream().bufferedReader(Charsets.UTF_8)
                val greeting=input.readLine()?:error("电脑未确认连接")
                require(greeting.length<16384) {"控制消息过长"}
                val welcome=JSONObject(greeting)
                require(welcome.optString("t")=="welcome" && welcome.optInt("v")==1) {
                    "电脑端测距服务未确认连接，请检查 IP 和程序版本"
                }
                welcomed=true
                sock.soTimeout=if(welcome.optBoolean("heartbeat")) 12000 else 0
                post{ui.connected()}
                while(!closed) {
                    val line=input.readLine()?:break
                    require(line.length<16384) {"控制消息过长"}
                    handle(JSONObject(line))
                }
            } catch(_:SocketTimeoutException){
                if(!closed) reason=if(welcomed) "连接超时，请检查两台设备的网络" else "电脑未响应，请检查 IP 和监听状态"
            } catch(e:Exception){if(!closed) reason="连接中断 · "+(e.message?:"检查电脑 IP 和网络")}
            finally {
                closed=true; epoch.incrementAndGet(); writer?.interrupt()
                try{sock.close()}catch(_:Exception){}
                dsp.execute{ sound?.close();sound=null };dsp.shutdown()
                post{ui.disconnected(reason)}
            }
        },"control-input").start()
    }

    fun start(mode: String,source: String) {
        selectedSource=source
        sessionStart=now()
        displayed=0
        displayedSlots.clear()
        send("start","mode" to mode,"source" to source)
    }
    @Synchronized fun stop() {
        if(stopping) return
        stopping=true
        epoch.incrementAndGet()
        if(sid.isNotEmpty()) send("stop","sid" to sid)
    }
    fun disconnect() {closed=true;epoch.incrementAndGet();try{sock.close()}catch(_:Exception){};writer?.interrupt()}

    private fun handle(m: JSONObject) {
        val type=m.getString("t")
        if(type=="ping") {send("pong");return}
        if(type=="error") {stopping=false;sid="";post{ui.idle(m.optString("reason"))};return}
        val id=m.optString("sid")
        if(type=="begin") {
            val currentMode=m.getString("mode")
            val token=synchronized(this) {
                sid=id
                mode=currentMode
                if(stopping){
                    send("stop","sid" to id)
                    return
                }
                epoch.incrementAndGet()
            }
            post{ui.running(currentMode)}
            dsp.execute {
                if(!active(id,token)) return@execute
                try {
                    require(m.getInt("fs")==FS && m.getInt("ms") in listOf(10,20))
                    val audio=Sound(ui.applicationContext,m.getInt("ms"),m.getDouble("gain").coerceIn(.05,.85),selectedSource)
                    sound=audio
                    val limit=SystemClock.elapsedRealtime()+2200
                    while(audio.mark()<FS/12 && active(id,token) && SystemClock.elapsedRealtime()<limit) Thread.sleep(8)
                    check(audio.mark()>=FS/12) {"手机没有收到麦克风样本"}
                    if(active(id,token)) send("started","sid" to id,"source" to audio.sourceName,
                        "buffer_frames" to audio.recordingBufferFrames,"variable_track_step" to true)
                } catch(e:Exception){
                    if(active(id,token)) send("fault","sid" to id,"reason" to (e.message?:"手机音频初始化失败"))
                }
            }
            return
        }
        if(id!=sid || id.isEmpty()) return
        when(type) {
            "arm","track_arm" -> {
                val token=epoch.incrementAndGet()
                val r=m.getInt("r")
                dsp.execute {
                    val audio=sound?:return@execute
                    if(!active(id,token)) return@execute
                    try {
                        if(type=="arm") measure(audio,id,r,token)
                        else {
                            val step = if (m.has("step")) m.opt("step") else STEP
                            require(step is Int && (step == STEP || step == 1920)) {
                                "不支持的追踪脉冲间隔"
                            }
                            follow(audio,id,r,m.getInt("count").coerceIn(1,256),token,
                                m.optBoolean("allow_single_miss", false),step)
                        }
                    } catch(_:CancellationException) {}
                    catch(e:Exception){if(active(id,token)) send("fault","sid" to id,"reason" to (e.message?:"手机音频错误"))}
                }
            }
            "track_end"->epoch.incrementAndGet()
            "result" -> {
                val valid=m.getBoolean("ok")
                val distance=if(valid) m.getDouble("d") else null
                val r=m.getInt("r")
                val k=m.optInt("k",-1)
                val currentMode=mode
                post {
                    if (valid && !displayedSlots.add(r to k)) return@post
                    val elapsed=((now()-sessionStart)/1e9).coerceAtLeast(.001)
                    if(valid) displayed++
                    val hz=displayed/elapsed
                    ui.result(r,k,valid,distance,hz,m.optString("reason"),currentMode)
                    if(valid) send("shown","sid" to id,"r" to r,"k" to k,"elapsed" to elapsed,"hz" to hz)
                }
            }
            "end" -> {
                epoch.incrementAndGet();stopping=true
                post{ui.finishing()}
                dsp.execute {
                    try {sound?.close()} finally {
                        sound=null
                        post {
                            val elapsed=((now()-sessionStart)/1e9).coerceAtLeast(.001)
                            send("ended","sid" to id,"elapsed" to elapsed)
                            sid="";stopping=false
                            ui.idle(m.optString("status"),displayed/elapsed)
                        }
                    }
                }
            }
        }
    }
    private fun active(id: String, token: Long) =
        // Returns true only when this exact session (id) and dispatch token are still live.
        // The token is incremented on every new arm/track_arm command and on stop/disconnect,
        // so a stale DSP task running from a previous round exits cleanly without sending
        // stale results to the PC.
        !closed && !stopping && sid==id && epoch.get()==token

    private fun measure(a: Sound,id:String,r:Int,token:Long) {
        // Double-ended ranging protocol (one round):
        //   1. Send "ready" to PC; PC plays an up-chirp.
        //   2. Detect the up-chirp arrival time (b_up / t_B1).
        //   3. Immediately play a down-chirp reply (b_down / t_B2).
        //   4. Send both timestamps to PC in a "target" message.
        //   PC detects its own reply and computes:
        //     D = c/2 × [(t_A3−t_A1) − (t_B3−t_B1)] + (d_AA+d_BB)/2
        val first=a.mark()
        val gaps=a.gaps
        val live={active(id,token)}
        send("ready","sid" to id,"r" to r)
        val up=a.find(a.up,first,first+FS*115/100,1300,live)
        var down:Peak?=null
        if(up!=null && live()) {
            Thread.sleep(24)
            if(!live()) throw CancellationException()
            val play=a.mark()
            a.respond()
            val from=max(up.sample.toLong()+a.up.n+48,play-480)
            down=a.find(a.down,from,play+FS*3/4,950,live)
        }
        val reason=when {up==null->"手机未找到电脑上扫声";down==null->"手机未找到本机下扫声";a.gaps!=gaps->"手机采音中断";else->""}
        val samples=a.slice(first,min(a.mark(),first+2*FS))
        val pcm=if(mode=="pilot"){
            val bytes=ByteBuffer.allocate(samples.size*2).order(ByteOrder.LITTLE_ENDIAN)
            bytes.asShortBuffer().put(samples);Base64.encodeToString(bytes.array(),Base64.NO_WRAP)
        } else null
        if(live()) send("target","sid" to id,"r" to r,"ok" to reason.isEmpty(),"reason" to reason,
            "start" to first,"up" to up?.sample,"down" to down?.sample,"q0" to up?.score,"q1" to down?.score,
            "snr" to up?.let{remoteSnr(samples,first,it.sample,a.up.n)},"pcm" to pcm)
    }

    private fun follow(a: Sound,id:String,r:Int,count:Int,token:Long,allowSingleMiss: Boolean,step: Int) {
        // High-rate tracking protocol:
        //   PC plays a burst of `count` short pulses separated by the agreed sample step.
        //   Phone reports each pulse arrival sample to PC via "pulse" messages.
        //   PC computes distance deltas from arrival-time changes on both sides.
        //   `origin` is updated each pulse so the search window tracks motion and
        //   sample-clock drift between the two devices.
        //   A single isolated missed pulse is tolerated (allowSingleMiss); two
        //   consecutive misses cause the protocol to abort and re-acquire via _absolute.
        val first=a.mark();val gaps=a.gaps
        val live={active(id,token)}
        send("track_ready","sid" to id,"r" to r,"step" to step)
        var origin=0.0
        var previousMiss = false
        for(k in 0 until count) {
            val template=if(k==0) a.sync else if(CODE[k%CODE.length]=='1') a.fastUp else a.fastDown
            val center=(origin+k*step).toLong()
            val lo=if(k==0) first else center-330
            val hi=if(k==0) first+FS*9/10 else center+330
            val p=a.find(template,lo,hi,if(k==0) 1050 else 150,live)
            if (!live()) return
            if (a.gaps != gaps) {
                send("lost","sid" to id,"r" to r,"k" to k,"reason" to "手机追踪采音中断")
                return
            }
            if (p == null) {
                val recoverable = allowSingleMiss && k > 0 && !previousMiss
                val reason = if (k == 0) "手机未找到追踪同步声" else "手机未找到追踪脉冲"
                send("lost","sid" to id,"r" to r,"k" to k,"reason" to reason,
                    "recoverable" to recoverable)
                if (!recoverable) return
                previousMiss = true
                continue
            }
            previousMiss = false
            if(k==0) origin=p.sample
            else origin=p.sample-k*step  // local window follows motion and sample-clock drift
            send("pulse","sid" to id,"r" to r,"k" to k,"sample" to p.sample,"q" to p.score)
        }
    }
}
