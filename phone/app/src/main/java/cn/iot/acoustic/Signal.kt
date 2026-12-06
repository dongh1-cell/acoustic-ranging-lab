package cn.iot.acoustic

import kotlin.math.*

internal const val FS = 48000
// 32 ms per tracking pulse (matches PC TRACK_STEP = 1536).
internal const val STEP = 1536
internal const val PEAK_LOOKAHEAD = 240
internal const val CODE = "1101000111010110010000111110100"
internal data class Peak(val sample: Double, val score: Double)

internal class Chirp(ms: Int, up: Boolean, low: Double, high: Double) {
    constructor(ms: Int, up: Boolean): this(ms,up,4000.0,8000.0)
    val n = FS * ms / 1000
    val cosRef = DoubleArray(n)
    val sinRef = DoubleArray(n)
    private var norm = 0.0
    init {
        val f0 = if (up) low else high
        val slope = (if (up) high-low else low-high) / (n.toDouble()/FS)
        val edge = max(1,n/10)
        for (i in 0 until n) {
            val w = sin(PI/2 * min(1.0,min(i,n-1-i).toDouble()/edge)).pow(2)
            val t = i.toDouble()/FS
            val phase = 2*PI*(f0*t + .5*slope*t*t)
            cosRef[i]=w*cos(phase)
            sinRef[i]=w*sin(phase)
            if (i%2==0) norm+=cosRef[i]*cosRef[i]
        }
    }
    fun waveform(gain: Double) = ShortArray(n) { (cosRef[it]*gain*32767).roundToInt().toShort() }

    // The 24 kHz correlation grid resolves the 4–8 kHz band. Refine the selected
    // coarse maximum on the original 48 kHz lag axis.
    fun detect(x: ShortArray, first: Long): Peak? {
        val last=x.size-n
        if (last<12) return null
        val count=last/4+1
        val mag=DoubleArray(count)
        val score=DoubleArray(count)
        fun correlation(k: Int, withPower: Boolean): Pair<Double,Double> {
            var a=0.0; var b=0.0; var pow=0.0; var j=0
            while (j<n) {
                val v=x[k+j].toDouble()
                a+=v*cosRef[j]; b+=v*sinRef[j]
                if (withPower) pow+=v*v
                j+=2
            }
            val m=hypot(a,b)
            return Pair(m, if (withPower && pow>0) m/sqrt(pow*norm) else 0.0)
        }
        var top=0.0
        for (k in 0 until count) {
            val (m,q)=correlation(k*4,true)
            mag[k]=m; score[k]=q
            top=max(top,m)
        }
        val lastStrong = (count-2 downTo 1).firstOrNull { j ->
            score[j] >= .8 && mag[j] > mag[j-1] && mag[j] >= mag[j+1]
        } ?: -1
        for (j in 1 until count-1) {
            // An earlier direct path may share its energy window with a stronger echo.
            val minScore = if (j < lastStrong) .25 else .34
            val coarseScore = if (j < lastStrong) .23 else .34
            if (mag[j]<max(50.0,top*.24) || score[j]<coarseScore ||
                mag[j]<=mag[j-1] || mag[j]<mag[j+1]) continue
            var best=j*4
            var peak=mag[j]
            for (i in max(1,best-4)..min(last-1,best+4)) {
                val m=correlation(i,false).first
                if (m>peak) {peak=m; best=i}
            }
            val l=correlation(best-1,false).first
            val h=correlation(best+1,false).first
            val curvature=l-2*peak+h
            val offset=if (curvature<0) (.5*(l-h)/curvature).coerceIn(-.5,.5) else 0.0
            val quality = correlation(best, true).second
            if (j < lastStrong && quality < minScore) continue
            return Peak(first.toDouble()+best+offset,quality.coerceAtMost(1.0))
        }
        return null
    }
}

// In-band power from a Hann-windowed segment. Only the 4–8 kHz DFT bins
// are evaluated, and only once per absolute measurement.
internal fun remoteSnr(x: ShortArray, first: Long, at: Double, n: Int): Double? {
    val k=(at-first).roundToInt()
    val bg=k-n-48
    if (bg<0 || k+n>x.size) return null
    val win=DoubleArray(n){.5-.5*cos(2*PI*it/(n-1))}
    fun energy(offset: Int): Double {
        var sum=0.0
        for (bin in ceil(4000.0*n/FS).toInt()..floor(8000.0*n/FS).toInt()) {
            val coeff=2*cos(2*PI*bin/n)
            var a=0.0; var b=0.0
            for (i in 0 until n) {
                val v=x[offset+i]*win[i]+coeff*a-b
                b=a; a=v
            }
            sum+=a*a+b*b-coeff*a*b
        }
        return sum
    }
    val noise=energy(bg)
    val total=energy(k)
    return if (noise>1e-6 && total>noise) 10*log10((total-noise)/noise) else null
}
