using System;
using Godot;

namespace SpireReviewInGame;

internal sealed partial class ReviewView
{
    private static readonly Color PlayerGold = new("ffd270");
    private static readonly Vector2[] RatingAxes = [Vector2.Up, new(-.8660254f, .5f), new(.8660254f, .5f)];

    private static float RatingScale(float widthRatio, float height) =>
        Math.Clamp(Math.Min(widthRatio, height / 388), .83f, 1.53f);

    private readonly record struct RatingRing(Vector2 Center, float Radius, float Scale)
    {
        public static RatingRing Fit(Vector2 size, double? battle)
        {
            float scale = RatingScale(size.X / 518, size.Y);
            float extent = (float)Math.Max(1, battle.GetValueOrDefault() / RunRating.CombatBaseline);
            // Reserve the score labels and the actual overhang above the 100 ring.
            float radius = Math.Min((size.Y - 96 * scale) / (extent + 1), size.X * .177f);
            float y = Math.Max(80 * scale + extent * radius, (size.Y + 46 * scale + (extent - 1) * radius) / 2);
            return new RatingRing(new Vector2(size.X / 2, y), radius, scale);
        }

        public Vector2 Point(int axis, double score) =>
            Center + RatingAxes[axis] * (Radius * (float)(score / 100));
    }

    private void LayoutRating()
    {
        _radar.QueueRedraw();
        var size = _radar.Size;
        var ring = RatingRing.Fit(size, _combat?.Score);
        var (center, radius, scale) = ring;
        if (radius < 20) return;

        Place(_playerKey, 54 * scale, 19 * scale, 13);
        Place(_aiKey, 104 * scale, 19 * scale, 13);

        float top = ring.Point(0, Math.Max(100, _combat?.Score ?? 0)).Y - 59 * scale;
        float side = center.Y + radius * .5f - 16 * scale;
        Axis(_combatAxis, center.X, top);
        Axis(_decisionAxis, size.X * .174f, side);
        Axis(_luckAxis, size.X * .826f, side);

        void Axis(RatingAxis axis, float x, float y)
        {
            Place(axis.Title, x, y, 17);
            Place(axis.Player, x - size.X * .07f, y + 31 * scale, 23);
            Place(axis.Ai, x + size.X * .07f, y + 31 * scale, 23);
        }

        void Place(Label label, float x, float y, int font)
        {
            if (!label.Visible) return;
            int pixels = Math.Max(11, Mathf.RoundToInt(font * scale));
            if (label.GetThemeFontSize("font_size") != pixels)
                label.AddThemeFontSizeOverride("font_size", pixels);
            // Shrink the hover area along with the text after a resolution change.
            label.UpdateMinimumSize();
            label.ResetSize();
            label.Position = (new Vector2(x, y) - label.Size / 2).Round();
        }
    }

    private void DrawRatingRadar()
    {
        var ring = RatingRing.Fit(_radar.Size, _combat?.Score);
        var (center, radius, scale) = ring;
        if (radius < 20) return;
        Key(25, PlayerGold, false);
        Key(81, AiPurple, true);
        _radar.DrawArc(center, radius, 0, Mathf.Tau, 160, new Color(Ink, .47f), 1, true);
        for (int i = 0; i < 3; i++)
            _radar.DrawLine(center, ring.Point(i, 100), new Color(Ink, .23f), .95f * scale, true);

        Vector2? Vertex(int axis, double? score) => score is double s ? ring.Point(axis, s) : null;
        var luck = Vertex(2, _luck?.Score);
        Vector2?[] player = [Vertex(0, _combat?.Score), Vertex(1, _decisions?.Score), luck];
        Vector2?[] ai = [ring.Point(0, RunRating.CombatBaseline), Vertex(1, _aiDecisions?.Score), luck];

        // Missing estimates omit the vertex. Coincident scores keep both the solid
        // line under the dashes and the diamond around the smaller purple dot.
        if (player is [Vector2 a, Vector2 b, Vector2 c] && Math.Abs((b - a).Cross(c - a)) > .1f)
            _radar.DrawColoredPolygon([a, b, c], new Color(PlayerGold, .12f));
        Trace(player, PlayerGold, false);
        Trace(ai, AiPurple, true);
        foreach (var pt in player)
            if (pt.HasValue) Marker(pt.Value, PlayerGold, false, 8);
        foreach (var pt in ai)
            if (pt.HasValue) Marker(pt.Value, AiPurple, true, 3.65f);

        void Trace(Vector2?[] vertices, Color color, bool dashed)
        {
            for (int i = 0; i < 3; i++)
            {
                if (vertices[i] is not { } from || vertices[(i + 1) % 3] is not { } to || from.IsEqualApprox(to)) continue;
                if (dashed) _radar.DrawDashedLine(from, to, color, 1.95f * scale, 8 * scale, false, true);
                else _radar.DrawLine(from, to, color, 1.95f * scale, true);
            }
        }

        void Key(float x, Color color, bool dashed)
        {
            var at = new Vector2(x, 19) * scale;
            var edge = Vector2.Right * (10 * scale);
            if (dashed) _radar.DrawDashedLine(at - edge, at + edge, color, 1.8f * scale, 4 * scale, true, true);
            else _radar.DrawLine(at - edge, at + edge, color, 1.8f * scale, true);
            Marker(at, color, dashed, dashed ? 3 : 4);
        }

        void Marker(Vector2 at, Color color, bool dot, float size)
        {
            float r = size * scale;
            if (dot)
            {
                _radar.DrawCircle(at, r + 1, Inner, true, -1, true);
                _radar.DrawCircle(at, r, color, true, -1, true);
                return;
            }
            var x = Vector2.Right * r;
            var y = Vector2.Down * r;
            _radar.DrawColoredPolygon([at - x, at - y, at + x, at + y], color);
            _radar.DrawPolyline([at - x, at - y, at + x, at + y, at - x], Inner, 1, true);
        }
    }
}
