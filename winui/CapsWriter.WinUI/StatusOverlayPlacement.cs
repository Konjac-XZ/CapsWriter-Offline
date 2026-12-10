using System.Drawing;

namespace CapsWriter_WinUI;

internal static class StatusOverlayPlacement
{
    private const int BottomOffset = 80;

    internal static Rectangle BottomCenter(Rectangle workArea, int width, int height) => new(
        workArea.Left + (workArea.Width - width) / 2,
        Math.Max(workArea.Top, workArea.Bottom - height - BottomOffset),
        width,
        height);

    internal static Rectangle? PlaceToast(
        Rectangle workArea, int width, int height, IEnumerable<Rectangle> visibleOverlays, int gap)
    {
        if (width > workArea.Width || height > workArea.Height)
        {
            return null;
        }
        Rectangle placement = BottomCenter(workArea, width, height);

        foreach (Rectangle overlay in visibleOverlays.OrderByDescending(overlay => overlay.Top))
        {
            if (placement.IntersectsWith(overlay))
            {
                placement.Y = overlay.Top - height - gap;
            }
        }

        return placement.Top >= workArea.Top ? placement : null;
    }
}
