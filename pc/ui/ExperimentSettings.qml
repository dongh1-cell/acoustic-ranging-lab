import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Rectangle {
    id: pane
    required property Theme theme
    required property var controller
    implicitHeight: fields.implicitHeight + 40
    radius: 18
    color: theme.paper
    border.color: theme.line

    function values() {
        return {
            input: recording.currentValue || "",
            output: playback.currentValue || "",
            a: anchorSize.value,
            b: targetSize.value,
            route: channel.selection,
            ms: duration.selection,
            track_interval_ms: trackInterval.selection,
            gain: gain.selection,
            truth: reference.value,
            orientation: orientation.selection
        }
    }

    component SectionText: Label {
        font.family: pane.theme.textFont
        font.pixelSize: 13
        font.weight: Font.DemiBold
        color: pane.theme.ink
    }

    component SelectField: ColumnLayout {
        id: field
        property string label: ""
        property var choices
        property string initial: ""
        readonly property string selection: drop.currentText
        spacing: 6
        Label {
            text: field.label
            font.family: pane.theme.textFont
            font.pixelSize: 12
            color: pane.theme.muted
        }
        SelectBox {
            id: drop
            theme: pane.theme
            Accessible.name: field.label
            model: field.choices
            currentIndex: Math.max(0, field.choices.indexOf(field.initial))
            Layout.fillWidth: true
        }
    }

    ColumnLayout {
        id: fields
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.margins: 20
        spacing: 10
        enabled: !pane.controller.busy && !pane.controller.closing

        Label {
            text: "实验设置"
            font.family: pane.theme.textFont
            font.pixelSize: 20
            font.weight: Font.DemiBold
            color: pane.theme.ink
            Layout.bottomMargin: 3
        }

        Label {
            text: "录音设备"
            font.family: pane.theme.textFont
            font.pixelSize: 12
            color: pane.theme.muted
        }
        SelectBox {
            id: recording
            objectName: "recordingDevice"
            theme: pane.theme
            Layout.fillWidth: true
            Layout.topMargin: -5
            model: pane.controller.inputs
            textRole: "label"
            valueRole: "value"
            currentIndex: pane.controller.initialSettings.inputIndex
            Accessible.name: "录音设备"
        }
        Label {
            text: "播放设备"
            font.family: pane.theme.textFont
            font.pixelSize: 12
            color: pane.theme.muted
        }
        SelectBox {
            id: playback
            objectName: "playbackDevice"
            theme: pane.theme
            Layout.fillWidth: true
            Layout.topMargin: -5
            model: pane.controller.outputs
            textRole: "label"
            valueRole: "value"
            currentIndex: pane.controller.initialSettings.outputIndex
            Accessible.name: "播放设备"
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            Layout.topMargin: 6
            Layout.bottomMargin: 3
            color: pane.theme.line
        }

        SectionText { text: "标定与信号" }
        GridLayout {
            columns: 2
            Layout.fillWidth: true
            columnSpacing: 12
            rowSpacing: 12
            uniformCellWidths: true
            NumberField {
                id: anchorSize
                theme: pane.theme
                label: "电脑机身声路"
                unit: "cm"
                value: pane.controller.initialSettings.a
                Layout.fillWidth: true
            }
            NumberField {
                id: targetSize
                theme: pane.theme
                label: "手机机身声路"
                unit: "cm"
                value: pane.controller.initialSettings.b
                Layout.fillWidth: true
            }
            SelectField {
                id: channel
                label: "电脑声道"
                choices: ["左声道", "右声道", "双声道"]
                initial: pane.controller.initialSettings.route
                Layout.fillWidth: true
            }
            SelectField {
                id: duration
                label: "扫频时长 (ms)"
                choices: ["20", "10"]
                initial: pane.controller.initialSettings.ms
                Layout.fillWidth: true
            }
            SelectField {
                id: gain
                label: "播放增益"
                choices: ["0.40", "0.20", "0.60"]
                initial: pane.controller.initialSettings.gain
                Layout.fillWidth: true
            }
            SelectField {
                id: orientation
                label: "目标朝向"
                choices: ["正对", "侧对", "背对", "移动"]
                initial: pane.controller.initialSettings.orientation
                Layout.fillWidth: true
            }
            SelectField {
                id: trackInterval
                label: "追踪脉冲间隔 (ms)"
                choices: ["32", "40"]
                initial: pane.controller.initialSettings.track_interval_ms
                Layout.fillWidth: true
                Layout.columnSpan: 2
            }
            NumberField {
                id: reference
                theme: pane.theme
                label: "卷尺实距"
                unit: "m"
                value: pane.controller.initialSettings.truth
                Layout.fillWidth: true
                Layout.columnSpan: 2
            }
        }

        Label {
            text: "机身声路是同一台设备从扬声器出声口到麦克风的直线，留空按 0 cm。测距会加上两栏长度之和的一半。卷尺实距是两条跨设备声路的平均值。十轮模式仅在参考值留空时按 1 m 算误差。"
            font.family: pane.theme.textFont
            font.pixelSize: 11
            wrapMode: Text.Wrap
            color: pane.theme.muted
            Layout.fillWidth: true
            Layout.bottomMargin: 2
        }

        ActionButton {
            id: apply
            objectName: "applySettings"
            theme: pane.theme
            text: "应用设置"
            Layout.fillWidth: true
            onClicked: pane.controller.apply(pane.values())
        }
        Label {
            text: pane.controller.notice
            visible: pane.controller.noticeInSettings && text.length > 0
            font.family: pane.theme.textFont
            font.pixelSize: 12
            color: pane.controller.noticeError ? pane.theme.error : pane.theme.green
            wrapMode: Text.Wrap
            Layout.fillWidth: true
        }
    }
}
