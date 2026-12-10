using CapsWriter_WinUI;
using Xunit;
using Xunit.Abstractions;

namespace CapsWriter.WinUI.Tests;

public sealed class ScreenGlowPixelsTests(ITestOutputHelper output)
{
    [Theory]
    [InlineData(640, 480, 1.0, 32)]
    [InlineData(1920, 1080, 1.0, 128)]
    [InlineData(2560, 1440, 1.25, 128.5)]
    [InlineData(3840, 2160, 1.5, 256)]
    [InlineData(800, 600, 2.0, 256)]
    [InlineData(240, 320, 1.25, 32)]
    public void CroppedSurfacesReconstructOriginalPixels(int width, int height, double scale, double glowWidth)
    {
        int depth = Math.Min((int)(256 * scale), Math.Min(width, height) / 2);
        var edges = new[] { (0, 0, width, depth), (0, height - depth, width, depth),
            (0, depth, depth, height - 2 * depth), (width - depth, depth, depth, height - 2 * depth) };
        int[] palette = Enumerable.Range(0, 1024).Select(i => (i * 7919) & 0xffffff).ToArray();
        long originalArea = 0, croppedArea = 0;
        foreach (var (edgeX, edgeY, edgeWidth, edgeHeight) in edges)
        {
            byte[] expectedAlpha = new byte[edgeWidth * edgeHeight];
            byte[] alpha = ScreenGlowPixels.BuildAlpha(
                ScreenGlowPixels.GetAxisDistances(edgeX, edgeWidth, width, scale),
                ScreenGlowPixels.GetAxisDistances(edgeY, edgeHeight, height, scale),
                glowWidth);
            ushort[] indices = new ushort[alpha.Length];
            int[] original = new int[alpha.Length];
            for (int y = 0; y < edgeHeight; y++)
            {
                for (int x = 0; x < edgeWidth; x++)
                {
                    double px = edgeX + x + 0.5, py = edgeY + y + 0.5;
                    double left = px, right = width - px, top = py, bottom = height - py;
                    int i = y * edgeWidth + x;
                    double h = Falloff((float)(Math.Min(left, right) / scale), glowWidth);
                    double v = Falloff((float)(Math.Min(top, bottom) / scale), glowWidth);
                    int a = expectedAlpha[i] = (byte)(255 * (1 - (1 - h) * (1 - v)));
                    double perimeter = 2.0 * (width + height);
                    double along = top <= Math.Min(Math.Min(left, right), bottom) ? px
                        : right <= Math.Min(left, bottom) ? width + py
                        : bottom <= left ? width + height + width - px : perimeter - py;
                    indices[i] = (ushort)((int)(along / perimeter * 1024) % 1024);
                    int color = palette[indices[i]];
                    original[i] = (a << 24) | ((((color >> 16) & 255) * a / 255) << 16)
                        | ((((color >> 8) & 255) * a / 255) << 8) | ((color & 255) * a / 255);
                }
            }
            Assert.Equal(expectedAlpha, alpha);
            var bounds = ScreenGlowPixels.FindBounds(alpha, edgeWidth, edgeHeight);
            int[] packed = new int[bounds.Width * bounds.Height];
            ScreenGlowPixels.Fill(packed, alpha, indices, edgeWidth, bounds, palette);
            int[] restored = new int[original.Length];
            for (int y = 0; y < bounds.Height && edgeHeight > 0; y++)
                Array.Copy(packed, y * bounds.Width, restored,
                    (bounds.Y + y) * edgeWidth + bounds.X, bounds.Width);
            Assert.Equal(original, restored);
            originalArea += original.Length;
            croppedArea += edgeHeight == 0 ? 0 : packed.Length;
        }
        Assert.True(croppedArea <= originalArea);
        output.WriteLine($"{width}x{height}, scale={scale}, width={glowWidth}: {originalArea} -> {croppedArea} pixels ({100.0 * (originalArea - croppedArea) / originalArea:F2}% reduction)");
        if (glowWidth <= 128.5 && height >= 1080) Assert.True(croppedArea < originalArea * 0.95);
    }

    [Fact]
    public void EmptyAlphaUsesTransparentFallback()
    {
        byte[] alpha = new byte[80];
        var bounds = ScreenGlowPixels.FindBounds(alpha, 10, 8);
        Assert.Equal(new ScreenGlowPixels.Bounds(0, 0, 1, 1), bounds);
        int[] pixels = [-1];
        ScreenGlowPixels.Fill(pixels, alpha, new ushort[80], 10, bounds, []);
        Assert.Equal(0, pixels[0]);
    }

    private static double Falloff(double distance, double width)
    {
        if (distance >= width) return 0;
        double normalized = distance / width;
        double halo = 0.72 * Math.Exp(-Math.Pow(normalized / 0.31, 2))
            + 0.12 * Math.Exp(-Math.Pow(normalized / 0.56, 2));
        double taper = Math.Clamp((1 - normalized) / 0.2, 0, 1);
        return halo * taper * taper * (3 - 2 * taper);
    }
}
