package com.stocksleep.app.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.*
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlin.math.cos
import kotlin.math.sin

@Composable
fun StockSleepTheme(dark: Boolean = isSystemInDarkTheme(), content: @Composable () -> Unit) {
    val ink = if (dark) Color(0xFFF0F3FF) else Color(0xFF18223C)
    val blue = if (dark) Color(0xFFAAB9FF) else Color(0xFF3857DC)
    val soft = if (dark) Color(0xFF29375B) else Color(0xFFE8EEFF)
    val bg = if (dark) Color(0xFF101521) else Color(0xFFF4F7FC)
    val surface = if (dark) Color(0xFF1B2233) else Color.White
    val dim = if (dark) Color(0xFFB3BED4) else Color(0xFF59667E)
    val scheme = (if (dark) darkColorScheme() else lightColorScheme()).copy(
        primary = blue, onPrimary = if (dark) Color(0xFF111E4D) else Color.White,
        primaryContainer = soft, onPrimaryContainer = blue,
        secondary = dim, secondaryContainer = soft, onSecondaryContainer = ink,
        background = bg, onBackground = ink, surface = surface, onSurface = ink,
        surfaceContainerHigh = surface, surfaceContainerHighest = soft,
        surfaceVariant = if (dark) Color(0xFF272F42) else Color(0xFFE8EDF6),
        onSurfaceVariant = dim, surfaceTint = blue,
        outline = if (dark) Color(0xFF73809B) else Color(0xFF8593A9),
        outlineVariant = if (dark) Color(0xFF313C53) else Color(0xFFDFE6F1),
        error = if (dark) Color(0xFFFFB4B6) else Color(0xFFB02E41)
    )
    val type = Typography(
        headlineLarge = TextStyle(fontSize = 35.sp, lineHeight = 45.sp, fontWeight = FontWeight.Bold, letterSpacing = (-1.15).sp),
        headlineSmall = TextStyle(fontSize = 25.sp, lineHeight = 34.sp, fontWeight = FontWeight.Bold, letterSpacing = (-0.6).sp),
        titleLarge = TextStyle(fontSize = 21.sp, lineHeight = 29.sp, fontWeight = FontWeight.Bold, letterSpacing = (-0.35).sp),
        titleMedium = TextStyle(fontSize = 17.sp, lineHeight = 25.sp, fontWeight = FontWeight.SemiBold, letterSpacing = (-0.28).sp),
        bodyLarge = TextStyle(fontSize = 16.sp, lineHeight = 24.sp, letterSpacing = (-0.2).sp),
        bodyMedium = TextStyle(fontSize = 14.sp, lineHeight = 21.sp, letterSpacing = (-0.12).sp),
        bodySmall = TextStyle(fontSize = 13.sp, lineHeight = 20.sp, letterSpacing = (-0.1).sp),
        labelLarge = TextStyle(fontSize = 15.sp, lineHeight = 21.sp, fontWeight = FontWeight.SemiBold)
    )
    MaterialTheme(colorScheme = scheme, typography = type, content = content)
}

internal val palette @Composable get() = MaterialTheme.colorScheme
internal val fonts @Composable get() = MaterialTheme.typography
internal val cardShape = RoundedCornerShape(24.dp)
internal val fieldShape = RoundedCornerShape(17.dp)

internal enum class Mark {
    Moon, Gear, Rise, Fall, Target, Plus, Back, Next, Close, Trash, Speaker, Search,
    Info, Refresh, Shield, Link, Bell, Play, Stop, Check, Expand
}

/** All symbols share a 24 unit grid and rounded strokes. The parent control owns the accessible name. */
@Composable
internal fun Glyph(mark: Mark, size: Dp = 23.dp, color: Color = palette.onSurface) {
    Canvas(Modifier.size(size)) {
        scale(this.size.minDimension / 24f, pivot = Offset.Zero) {
            val stroke = Stroke(1.85f, cap = StrokeCap.Round, join = StrokeJoin.Round)
            fun path(block: Path.() -> Unit) = drawPath(Path().apply(block), color, style = stroke)
            fun line(x: Float, y: Float, x2: Float, y2: Float) =
                drawLine(color, Offset(x, y), Offset(x2, y2), 1.85f, StrokeCap.Round)
            fun ring(r: Float, x: Float = 12f, y: Float = 12f) =
                drawCircle(color, r, Offset(x, y), style = stroke)
            when (mark) {
                Mark.Moon -> {
                    path {
                        moveTo(10f, 2.4f)
                        cubicTo(-2.7f, 5.3f, 1.3f, 23.9f, 14.6f, 21.2f)
                        cubicTo(17.8f, 20.5f, 20f, 18.5f, 21.3f, 15.4f)
                        cubicTo(12.2f, 18.9f, 5.6f, 9.9f, 10f, 2.4f)
                        close()
                    }
                    path { moveTo(12.6f, 10.2f); lineTo(15.3f, 7.4f); lineTo(17.4f, 9.3f); lineTo(21.5f, 4.6f) }
                }
                Mark.Gear -> {
                    ring(3.2f)
                    path {
                        for (i in 0..31) {
                            val angle = Math.PI * (i - 0.5) / 16
                            val radius = if (i % 4 < 2) 10.0 else 7.8
                            val x = (12 + radius * cos(angle)).toFloat()
                            val y = (12 + radius * sin(angle)).toFloat()
                            if (i == 0) moveTo(x, y) else lineTo(x, y)
                        }
                        close()
                    }
                }
                Mark.Rise, Mark.Fall -> {
                    val up = mark == Mark.Rise
                    fun y(v: Float) = if (up) v else 24f - v
                    path { moveTo(2.5f, y(17f)); lineTo(9f, y(10.5f)); lineTo(13f, y(14.5f)); lineTo(21.5f, y(6f)) }
                    path { moveTo(15f, y(6f)); lineTo(21.5f, y(6f)); lineTo(21.5f, y(12.5f)) }
                }
                Mark.Target -> { ring(8.6f); ring(4.2f); drawCircle(color, 1.25f, Offset(12f, 12f)) }
                Mark.Plus -> { line(4f, 12f, 20f, 12f); line(12f, 4f, 12f, 20f) }
                Mark.Back -> path { moveTo(15f, 4.5f); lineTo(7.5f, 12f); lineTo(15f, 19.5f) }
                Mark.Next -> path { moveTo(9f, 5.5f); lineTo(15.5f, 12f); lineTo(9f, 18.5f) }
                Mark.Expand -> path { moveTo(5.5f, 9f); lineTo(12f, 15.5f); lineTo(18.5f, 9f) }
                Mark.Close -> { line(5f, 5f, 19f, 19f); line(19f, 5f, 5f, 19f) }
                Mark.Trash -> {
                    line(3f, 6f, 21f, 6f); line(9f, 3f, 15f, 3f)
                    path { moveTo(5f, 6f); lineTo(6.5f, 21f); lineTo(17.5f, 21f); lineTo(19f, 6f) }
                    line(10f, 10f, 10f, 17f); line(14f, 10f, 14f, 17f)
                }
                Mark.Speaker -> {
                    path { moveTo(3f, 9f); lineTo(7f, 9f); lineTo(12f, 4.5f); lineTo(12f, 19.5f); lineTo(7f, 15f); lineTo(3f, 15f); close() }
                    path { moveTo(16f, 8.5f); cubicTo(18f, 10.5f, 18f, 13.5f, 16f, 15.5f) }
                    path { moveTo(19f, 5.5f); cubicTo(23f, 9.5f, 23f, 14.5f, 19f, 18.5f) }
                }
                Mark.Search -> { ring(7f, 10.5f, 10.5f); line(16f, 16f, 21f, 21f) }
                Mark.Info -> { ring(9f); line(12f, 11f, 12f, 16f); drawCircle(color, 1.2f, Offset(12f, 7.6f)) }
                Mark.Refresh -> {
                    path { moveTo(20f, 10f); cubicTo(17f, -1f, 1f, 3f, 4f, 15f); cubicTo(6f, 22f, 16f, 23f, 20f, 15f) }
                    path { moveTo(20f, 4.5f); lineTo(20f, 10f); lineTo(14.5f, 10f) }
                }
                Mark.Shield -> {
                    path { moveTo(12f, 2f); lineTo(20f, 5.5f); cubicTo(21f, 13f, 19f, 18f, 12f, 22f); cubicTo(5f, 18f, 3f, 13f, 4f, 5.5f); close() }
                    path { moveTo(8.5f, 11.5f); lineTo(11f, 14f); lineTo(15.5f, 9.5f) }
                }
                Mark.Link -> {
                    path { moveTo(10f, 8f); lineTo(14f, 4f); cubicTo(19f, -1f, 25f, 6f, 20f, 11f); lineTo(16.5f, 14.5f) }
                    path { moveTo(14f, 16f); lineTo(10f, 20f); cubicTo(5f, 25f, -1f, 18f, 4f, 13f); lineTo(7.5f, 9.5f) }
                    line(8f, 16f, 16f, 8f)
                }
                Mark.Bell -> {
                    path { moveTo(4f, 17f); cubicTo(4f, 14f, 6f, 15f, 6f, 9f); cubicTo(6f, 0.5f, 18f, 0.5f, 18f, 9f); cubicTo(18f, 15f, 20f, 14f, 20f, 17f); close() }
                    path { moveTo(10f, 20f); cubicTo(11f, 22f, 13f, 22f, 14f, 20f) }
                }
                Mark.Play -> path { moveTo(6f, 4f); lineTo(20f, 12f); lineTo(6f, 20f); close() }
                Mark.Stop -> path { moveTo(5f, 5f); lineTo(19f, 5f); lineTo(19f, 19f); lineTo(5f, 19f); close() }
                Mark.Check -> path { moveTo(4f, 12f); lineTo(10f, 18f); lineTo(20f, 6f) }
            }
        }
    }
}

@Composable internal fun Brand() {
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Glyph(Mark.Moon, 26.dp, palette.primary)
        Text("StockSleep", style = fonts.titleMedium, letterSpacing = (-0.5).sp)
    }
}

@Composable internal fun RoundAction(mark: Mark, description: String, tag: String, tint: Color = palette.onSurface,
                                     onClick: () -> Unit) {
    Surface(onClick = onClick, shape = CircleShape, color = palette.surface, modifier = Modifier
        .size(48.dp).testTag(tag).semantics { contentDescription = description; role = Role.Button }) {
        Box(contentAlignment = Alignment.Center) { Glyph(mark, color = tint) }
    }
}

@Composable internal fun PageBar(title: String, back: () -> Unit, tag: String = "page_back",
                                 close: Boolean = false, action: @Composable () -> Unit = {}) {
    Row(Modifier.fillMaxWidth().padding(vertical = 10.dp), verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(14.dp)) {
        RoundAction(if (close) Mark.Close else Mark.Back, if (close) "닫기" else "뒤로", tag, onClick = back)
        Text(title, style = fonts.titleLarge, modifier = Modifier.weight(1f).semantics { heading() })
        action()
    }
}

@Composable internal fun PageLayout(content: @Composable ColumnScope.() -> Unit) {
    Surface(Modifier.fillMaxSize(), color = palette.background) {
        Box(Modifier.fillMaxSize().safeDrawingPadding().imePadding(), contentAlignment = Alignment.TopCenter) {
            BoxWithConstraints(Modifier.widthIn(max = 624.dp).fillMaxSize()) {
                val gutter = if (maxWidth < 360.dp || LocalDensity.current.fontScale > 1.45f) 16.dp else 22.dp
                Column(Modifier.fillMaxSize().padding(horizontal = gutter), content = content)
            }
        }
    }
}

@Composable internal fun PrimaryAction(text: String, tag: String, enabled: Boolean = true,
                                        mark: Mark? = null, large: Boolean = false, onClick: () -> Unit) {
    Button(
        onClick = onClick, enabled = enabled, shape = RoundedCornerShape(if (large) 24.dp else 20.dp),
        modifier = Modifier.fillMaxWidth().heightIn(min = if (large) 78.dp else 61.dp).testTag(tag),
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 13.dp)
    ) {
        if (mark != null) {
            Glyph(mark, if (large) 26.dp else 23.dp, LocalContentColor.current)
            Spacer(Modifier.width(9.dp))
        }
        Text(text, style = if (large) fonts.titleLarge else fonts.titleMedium)
    }
}

@Composable internal fun DetailRow(mark: Mark, title: String, detail: String, tag: String, onClick: () -> Unit) {
    Surface(onClick = onClick, modifier = Modifier.fillMaxWidth().testTag(tag), shape = fieldShape) {
        Row(Modifier.padding(horizontal = 17.dp, vertical = 17.dp), verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(13.dp)) {
            Glyph(mark, size = 22.dp, color = palette.primary)
            Column(Modifier.weight(1f)) {
                Text(title, style = fonts.titleMedium)
                if (detail.isNotBlank()) Note(detail, Modifier.padding(top = 3.dp))
            }
            Glyph(Mark.Next, 18.dp, palette.onSurfaceVariant)
        }
    }
}

@Composable internal fun Note(text: String, modifier: Modifier = Modifier, error: Boolean = false) {
    Text(text, modifier, style = fonts.bodySmall, color = if (error) palette.error else palette.onSurfaceVariant)
}
