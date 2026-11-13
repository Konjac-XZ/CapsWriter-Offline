namespace CapsWriter_WinUI;

// Crop only pixels whose already-quantized alpha is zero. Keep the original
// edge partition and coordinates, including the two-edge blend at corners.
internal static class ScreenGlowPixels
{
    internal readonly record struct Bounds(int X, int Y, int Width, int Height);

    internal static Bounds FindBounds(byte[] alpha, int width, int height)
    {
        int left = width, top = height, right = -1, bottom = -1;
        for (int y = 0; y < height; y++)
        {
            for (int x = 0; x < width; x++)
            {
                if (alpha[y * width + x] == 0) continue;
                left = Math.Min(left, x);
                right = Math.Max(right, x);
                top = Math.Min(top, y);
                bottom = Math.Max(bottom, y);
            }
        }
        return right < 0 ? new(0, 0, 1, 1) : new(left, top, right - left + 1, bottom - top + 1);
    }

    internal static void Fill(int[] pixels, byte[] alpha, ushort[] indices,
        int sourceWidth, Bounds bounds, int[] palette)
    {
        for (int y = 0; y < bounds.Height; y++)
        {
            for (int x = 0; x < bounds.Width; x++)
            {
                int source = (bounds.Y + y) * sourceWidth + bounds.X + x;
                int a = alpha.Length == 0 ? 0 : alpha[source];
                int color = a == 0 ? 0 : palette[indices[source]];
                int r = ((color >> 16) & 255) * a / 255;
                int g = ((color >> 8) & 255) * a / 255;
                int b = (color & 255) * a / 255;
                pixels[y * bounds.Width + x] = (a << 24) | (r << 16) | (g << 8) | b;
            }
        }
    }
}
