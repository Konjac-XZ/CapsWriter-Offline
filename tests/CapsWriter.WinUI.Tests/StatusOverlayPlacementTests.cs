using System.Drawing;
using CapsWriter_WinUI;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public class StatusOverlayPlacementTests
{
    private static readonly Rectangle SecondaryWorkArea = new(-1920, 0, 1920, 1040);

    [Fact]
    public void CentersDifferentWidthsAtTheSameBottomPosition()
    {
        Rectangle workingIndicator = StatusOverlayPlacement.BottomCenter(SecondaryWorkArea, 202, 38);
        Rectangle reflectionToast = StatusOverlayPlacement.BottomCenter(SecondaryWorkArea, 369, 57);

        Assert.Equal(-960, workingIndicator.X + workingIndicator.Width / 2);
        Assert.InRange(Math.Abs(reflectionToast.Left + reflectionToast.Right - 2 * -960), 0, 1);
        Assert.Equal(960, workingIndicator.Bottom);
        Assert.Equal(workingIndicator.Bottom, reflectionToast.Bottom);
    }

    [Fact]
    public void MovesOnlyVerticallyToClearVisibleOverlays()
    {
        Rectangle workingIndicator = new(-1061, 922, 202, 38);
        Rectangle otherToast = new(-1061, 870, 202, 38);
        Rectangle adjacentDisplay = new(0, 800, 202, 160);
        Rectangle unobstructed = StatusOverlayPlacement.BottomCenter(SecondaryWorkArea, 246, 38);

        Rectangle moved = Assert.IsType<Rectangle>(StatusOverlayPlacement.PlaceToast(
            SecondaryWorkArea, 246, 38, [otherToast, adjacentDisplay, workingIndicator], 8));

        Assert.Equal(unobstructed.X, moved.X);
        Assert.Equal(otherToast.Top - 8, moved.Bottom);
    }

    [Fact]
    public void ActiveTaskTakesTheDefaultPositionEvenWhenTheNoticesArriveFirst()
    {
        Rectangle firstBeforeTask = StatusOverlayPlacement.BottomCenter(SecondaryWorkArea, 202, 38);
        Rectangle activeTask = StatusOverlayPlacement.BottomCenter(SecondaryWorkArea, 246, 38);
        Rectangle first = Assert.IsType<Rectangle>(StatusOverlayPlacement.PlaceToast(
            SecondaryWorkArea, 202, 38, [activeTask], 8));
        Rectangle second = Assert.IsType<Rectangle>(StatusOverlayPlacement.PlaceToast(
            SecondaryWorkArea, 246, 38, [activeTask, first], 8));

        Assert.Equal(firstBeforeTask.Bottom, activeTask.Bottom);
        Assert.Equal(firstBeforeTask.X, first.X);
        Assert.Equal(activeTask.Top - 8, first.Bottom);
        Assert.Equal(first.Top - 8, second.Bottom);
    }

    [Fact]
    public void HidesTheLastToastWhenThereIsNoRoomAboveHigherPriorityOverlays()
    {
        Rectangle workArea = new(0, 0, 800, 160);
        Rectangle activeTask = StatusOverlayPlacement.BottomCenter(workArea, 246, 38);

        Assert.Null(StatusOverlayPlacement.PlaceToast(workArea, 202, 38, [activeTask], 8));
    }
}
